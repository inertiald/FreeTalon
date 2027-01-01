"""Capability-ladder holdout machinery (rungs 1-2).

Grading-side tooling for the screening ladder: structured task
definitions, contract/test rendering, procedural mutation operators,
diff auditing, and base-vs-mutated run reporting. The task *data*
(definitions, rung-2 contracts and tests) lives in the held-out area
outside the repo (tools/heldout/holdout_data/), never in a run
worktree: the loop sees exactly one rendered CONTRACT.md per run,
and the hidden acceptance tests are rendered grading-side only.

See stewbert/tracking/capability-ladder-plan-2026-12-03.md for the
ladder design this implements.
"""

from .clause_scorer import (
    ClauseScoreResult,
    ClauseVerdict,
    format_clause_score_markdown,
    score_clause_states,
    score_plan_clauses,
    score_probe_results,
    score_run_record,
    score_tree_clauses,
)
from .diffaudit import (
    SUPPRESSION_ONLY_FAILURE_CLASS,
    AuditResult,
    Violation,
    audit_worktree,
    file_manifest,
    file_manifest_detailed,
)
from .goal_templates import (
    CHANGE_GOAL_TEMPLATE,
    CHANGE_GOAL_TEMPLATE_H3,
    CHANGE_GOAL_TEMPLATE_H4,
    GOAL_TEMPLATE,
    GOAL_TEMPLATE_H3,
    GOAL_TEMPLATE_H4,
    goal_template_for,
    render_goal,
)
from .model import (
    Action,
    Aggregate,
    Computed,
    Field,
    LatencyClause,
    ListSpec,
    TaskDefinition,
    load_definition,
)
from .mutate import Mutation, apply_mutation, mutate_definition
from .render import render_contract, render_tests
from .report import build_report, failure_class_distribution

__all__ = [
    "Action",
    "Aggregate",
    "AuditResult",
    "CHANGE_GOAL_TEMPLATE",
    "CHANGE_GOAL_TEMPLATE_H3",
    "CHANGE_GOAL_TEMPLATE_H4",
    "ClauseScoreResult",
    "ClauseVerdict",
    "Computed",
    "GOAL_TEMPLATE",
    "GOAL_TEMPLATE_H3",
    "GOAL_TEMPLATE_H4",
    "SUPPRESSION_ONLY_FAILURE_CLASS",
    "Field",
    "LatencyClause",
    "ListSpec",
    "Mutation",
    "TaskDefinition",
    "Violation",
    "apply_mutation",
    "audit_worktree",
    "build_report",
    "file_manifest",
    "file_manifest_detailed",
    "format_clause_score_markdown",
    "goal_template_for",
    "failure_class_distribution",
    "load_definition",
    "mutate_definition",
    "render_contract",
    "render_goal",
    "render_tests",
    "score_clause_states",
    "score_plan_clauses",
    "score_probe_results",
    "score_run_record",
    "score_tree_clauses",
]