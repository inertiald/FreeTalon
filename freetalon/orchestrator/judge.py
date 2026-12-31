"""The judge (loop Stage 5, M1): four decisions, all from measurements.

After each executor pass the judge looks at what was measured — never at
the model's recollection — and decides:

- ``CONTINUE`` — every node succeeded; the run proceeds to goal evaluation.
- ``RETRY`` — a failure looks transient (a timeout) and retries remain.
- ``REPLAN`` — a failure is informative (a criterion missed, a hypothesis
  refuted); the planner gets a structured brief, not a fresh prompt.
- ``ESCALATE`` — budget spent, stop condition hit, repeated UNMEASURABLE,
  no progress across re-plans, or a missing tool. The run ends honestly
  with its full attempt history.

Anti-self-deception rule (design doc): the judge may not lower a
threshold, edit a criterion, or reclassify a FAIL to keep a run alive.
Changing the contract is a human act, done between runs, in the open.

This module is a thin compatibility shim over ``freetalon.orchestrator.judging``
(decomposed in T-003). All public and internal symbols previously defined in or
re-exported by ``freetalon.orchestrator.judge`` remain importable from here.
"""

from __future__ import annotations

import ast
import hashlib
import json
import re
import shlex
import sysconfig
import time
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .branches import branch_verdicts as _branch_verdicts
from .branches import build_registry as _build_registry
from .contract_clauses import (
    PROBE_RESULTS_METADATA_KEY,
    WAIVERS_METADATA_KEY,
    clause_system_facts,
    clauses_from_metadata,
    landed_clause_ids,
    node_clause_declaration,
    uncovered_clauses,
)
from .critic import deterministic_hollow_evidence
from .judging import (
    _BRIEF_OUTPUT_INPUT_KEYS,
    _CHECK_LABEL_CAP,
    _DIAGNOSTIC_LINE_CHARS,
    _DIAGNOSTIC_MAX_CHARS,
    _DIAGNOSTIC_TAIL_LINES,
    _FAILING_TESTS_CAP,
    _PYTEST_FAILURE_RE,
    _REGRESSION_FACTS_CAP,
    _REPLAN_FAILED_NODES_MAX_CHARS,
    _REPLAN_MEMORY_MAX_CHARS,
    _REPLAN_SUMMARY_INPUT_VALUE_CHARS,
    _REPLAN_SUMMARY_MAX_ENTRIES,
    _REPLAN_SUMMARY_TEXT_CHARS,
    _SHELL_OPERATOR_TOKENS,
    _STDLIB_FRAME_MARKERS,
    _TRACEBACK_FRAME_RE_J,
    _UNITTEST_BARE_FAILURE_RE,
    _UNITTEST_FAILURE_RE,
    _UNITTEST_VALUE_FLAGS,
    _UNKNOWN_CONTENT,
    _VERBOSE_TEST_LINE_RE,
    BranchDecision,
    BranchDecisionSet,
    Decision,
    Judge,
    JudgeDecision,
    ProgressTracker,
    RepeatAssessment,
    _bound_failed_entries,
    _bound_memory,
    _brief_summary_entry,
    _brief_truncate_strings,
    _brief_truncate_text,
    _delta_declared_implements_error,
    _delta_materialized_implements_error,
    _delta_suspect_binding_error,
    _delta_test_write_error,
    _delta_test_write_no_sibling_error,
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
    _kept_command_nodes,
    _materialized_delta_paths,
    _named_tests_in_output,
    _node_command,
    _node_final_content,
    _node_output_text,
    _serialized_chars,
    _suspect_path_match,
    _test_file_from_test_id_j,
    _test_id_class_and_method,
    _tree_bytes,
    _unittest_invocation,
    _unittest_target_resolves,
    _unittest_targets,
    _varied_timeout_retry_command,
    assess_approach_repeat,
    check_states,
    command_repair_delta_nodes,
    command_repair_grounding_rejection,
    implementation_traceback,
    regressed_checks,
    timeout_diagnostics,
)
from .measure import VERDICT_UNMEASURABLE
from .memory import (
    approach_for,
    approach_payload,
    approach_signature,
    describe_signature,
    node_payload,
    normalize_payload,
    write_targets_for_node,
    write_targets_for_nodes,
)
from .models import ExecutionPlan, GoalContract, PlanNode, PlanStatus, RunBudget
from .substitutions import substitution_declaration_error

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
