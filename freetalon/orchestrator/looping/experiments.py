"""Experiment recording, repeat detection, lineage, and snapshot mixin."""
from __future__ import annotations


import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable

from ..branches import apply_skipped, apply_waiting, branch_verdicts, build_registry
from ..contract_clauses import (
    CLAUSES_METADATA_KEY,
    PROBE_RESULTS_METADATA_KEY,
    WAIVERS_METADATA_KEY,
    clause_evidence,
    clause_states,
    clauses_from_metadata,
    node_clause_declaration,
    probe_failures,
    probe_flips,
    probe_suspect_map,
    repair_family_key,
    repair_family_scope,
    run_contract_probes,
)
from ..critic import CriticSettings, critic_settings_from_env, review_write_nodes
from ..substitutions import (
    SUBSTITUTIONS_METADATA_KEY,
    active_substitution_records,
    build_substitution_record,
    clause_substitution_cap,
    declared_substitutions,
    node_substitution_declaration,
    substitutions_from_metadata,
)
from ..escalation import render_operator_message
from ..executor import Executor
from ..gates import GateStatus, GateStore, build_packet, compute_packet_hash
from ..judge import (
    BranchDecision,
    Decision,
    Judge,
    JudgeDecision,
    _is_timeout,
    assess_approach_repeat,
    check_states,
    regressed_checks,
    timeout_diagnostics,
)
from ..lineage import (
    LineageRecorder,
    defect_id_for_record,
    drain_pending_lineage,
    lineage_sink,
)
from ..measure import (
    VERDICT_FAIL,
    VERDICT_INCONCLUSIVE,
    VERDICT_PARTIAL,
    VERDICT_PASS,
    VERDICT_UNMEASURABLE,
    _compare,
)
from ..memory import (
    ExperimentStore,
    goal_key_for,
    write_targets_for_node,
    write_targets_for_nodes,
)
from ..models import (
    ExecutionPlan,
    GoalContract,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from ..stagnation import run_stagnation_scope
from ..localized_recovery import (
    LocalizedRecoveryBlockedError,
    localized_recovery_enabled,
)
from ..planner import (
    build_execution_plan,
    drain_pending_planner_attempts,
    execute_direct_repair_obligation,
    planner_attempt_sink,
    replan_from_brief,
    try_local_repair,
    try_scoped_edit_repair,
    _record_planner_attempt,
)
from ..run_store import RunStore, new_run_id
from ..state_store import ExecutionPlanStateStore
from ..tool_registry import ToolRegistry


from .types import (
    _BEHAVIOURAL_CRITERION_TYPES,
    _CONVERTIBLE_FAILURE_CLASSES,
    _STATUS_FOR_VERDICT,
    _TREE_SNAPSHOT_FILE_CAP,
    ReplanFn,
    RunResult,
)
from .helpers import (
    _replan_repetition_failure,
    _is_localized_blocked,
    _replan_failure_class,
    _blocked_closure_applies,
    _version_rank_key,
    _node_is_behavioural,
    _node_behaviourally_passed,
    _best_version_outcome,
    _clause_state_records,
    _shipped_override_gap,
    _repair_noop_record,
)


class _ExperimentsMixin:
    def _assess_plan_repeats(
        self, plan: ExecutionPlan, goal_key: str, domain: str
    ) -> tuple[str | None, list[str]]:
        """Adjudicate a plan's nodes against experiment memory.

        Returns (veto, warnings): the first vetoed repeat's human
        description, and the warnings for signature matches the
        substance check cleared to proceed. Matching is by approach
        signature (memory.approach_signature): the node's mechanism
        and targets, never its objective/hypothesis wording — and
        only against approaches that were actually tried (executed
        stage; see ExperimentStore.executed_approach_records). A
        signature match alone no longer vetoes: the substance check
        (judge.assess_approach_repeat) decides whether this plan is
        the approach that was measured FAIL — identical payload, or
        hollow by the deterministic confession rule — or a different
        payload that merely shares the mechanism and targets, which
        proceeds with the historical failure carried as a warning.
        Plumbing nodes (test runs, live checks, server starts) have
        no signature and can never be a repeat. A node carrying the
        system's repair note (``differs_by``, written only by the
        repair path when it splices a measured fix; parse strips any
        model-emitted value) is not a repeat — the change is
        acknowledged by the system itself.
        """
        records = self._memory_store.executed_approach_records(goal_key, domain)
        if not records:
            return None, []
        veto: str | None = None
        warnings: list[str] = []
        for node in plan.nodes:
            assessment = assess_approach_repeat(node, records)
            if assessment is None:
                continue
            if assessment.veto:
                if veto is None:
                    veto = assessment.reason
            else:
                warnings.append(assessment.reason)
        return veto, warnings

    def _find_repeated_approach(
        self, plan: ExecutionPlan, goal_key: str, domain: str
    ) -> str | None:
        """A node whose repeat of a recorded failed approach vetoes.

        The veto-only view of _assess_plan_repeats: a human
        description of the first substantively-repeating node, or
        None when every signature match was cleared by the substance
        check (or there was no match at all).
        """
        veto, _warnings = self._assess_plan_repeats(plan, goal_key, domain)
        return veto

    def _record_experiments(
        self,
        run_id: str,
        goal_key: str,
        domain: str,
        ran_nodes: list[PlanNode],
        measurements: list[dict[str, Any]],
        decision_value: str,
    ) -> None:
        """Append one experiment record per measured node (M2).

        Written to the SQLite memory store (cross-run) and to the run's
        memory.jsonl (per-run record). A node that passed records CONTINUE;
        a failed node records the judge's decision for the pass.
        """
        by_id = {m.get("node_id"): m for m in measurements}
        for node in ran_nodes:
            measurement = by_id.get(node.id) or node.measurement or {}
            if not measurement:
                continue
            # Decisions are stored uppercase (CONTINUE/RETRY/REPLAN/
            # ESCALATE) to match the design doc's experiment schema; the
            # judge's enum values are lowercase.
            node_decision = (
                "CONTINUE"
                if measurement.get("verdict") == VERDICT_PASS
                else decision_value.upper()
            )
            record = self._memory_store.record(
                run_id=run_id,
                goal_key=goal_key,
                domain=domain,
                node=node,
                measurement=measurement,
                decision=node_decision,
            )
            self._run_store.append_memory(run_id, record)

    def _reset_nodes(
        self,
        plan: ExecutionPlan,
        node_ids: list[str],
        command_overrides: dict[str, str] | None = None,
    ) -> None:
        """Return nodes to READY for a retry (M1).

        BACKLOG #160 (F5): a node the judge stamped a varied
        command for (a timed-out verify node) is reset WITH the
        override — re-executing the byte-identical command against
        a deterministic hang is what the variation exists to stop.
        The original command is preserved on the node under
        "timeout_retry_original_command" the first time an
        override lands, so the run record keeps what the plan
        authored. Nodes without an override reset unchanged,
        exactly as before.
        """
        overrides = command_overrides or {}
        for node in plan.nodes:
            if node.id in node_ids:
                node.status = PlanStatus.READY
                node.error = None
                node.measurement = {}
                override = overrides.get(node.id)
                if override:
                    inputs = dict(node.inputs or {})
                    key = (
                        "command"
                        if isinstance(inputs.get("command"), str)
                        else "cmd"
                    )
                    original = inputs.get(key)
                    if (
                        isinstance(original, str)
                        and original != override
                    ):
                        inputs.setdefault(
                            "timeout_retry_original_command", original
                        )
                        inputs[key] = override
                        node.inputs = inputs
        plan.touch()
        self._store.save(plan)

    @staticmethod
    def _lineage_node_records(
        nodes: list[PlanNode],
    ) -> list[dict[str, Any]]:
        """Per-node lineage facts for one plan version (build #29).

        The node's identity, objective, claw, its clause declaration
        (implements / verifies — read with the clause layer's own
        parser), its repair lineage fields (responds_to /
        differs_by), and whether it carries filled content, with
        that content's hash — never the content itself. Read-only:
        this shapes facts the plan already carries, for the
        recorder.
        """
        import hashlib

        records: list[dict[str, Any]] = []
        for node in nodes:
            implements, verifies, _error = node_clause_declaration(node)
            content = (node.inputs or {}).get("content")
            records.append(
                {
                    "id": node.id,
                    "objective": node.objective,
                    "assigned_claw": node.assigned_claw,
                    "implements": implements,
                    "verifies": verifies,
                    "responds_to": node.responds_to or None,
                    "differs_by": node.differs_by or None,
                    "has_content": isinstance(content, str),
                    "content_sha256": (
                        hashlib.sha256(
                            content.encode("utf-8")
                        ).hexdigest()
                        if isinstance(content, str)
                        else None
                    ),
                }
            )
        return records

    def _snapshot_version_tree(
        self, plan: ExecutionPlan, declared_targets_all: set[str]
    ) -> dict[str, bytes | None] | None:
        """Snapshot the produced files as this version left them.

        The target set is the union of declared write targets over
        every version so far (accumulated into
        ``declared_targets_all``), resolved against the plan's repo
        root exactly as the judge's missing-target check resolves
        them. A target maps to its content bytes, or None when it
        does not exist after this version. Returns None when the
        plan names no repo root — without a root there is no tree
        the loop is responsible for — or when no target is
        snapshot-able. Files over the cap and non-file paths are
        skipped: a version that cannot be snapshotted simply
        cannot be shipped back to.
        """
        root_value = (plan.metadata or {}).get("repo_root")
        if not root_value:
            return None
        root = Path(str(root_value))
        declared_targets_all.update(write_targets_for_nodes(plan.nodes))
        entries: dict[str, bytes | None] = {}
        for target in sorted(declared_targets_all):
            resolved = root / target
            try:
                if resolved.is_file():
                    if resolved.stat().st_size > _TREE_SNAPSHOT_FILE_CAP:
                        continue
                    entries[target] = resolved.read_bytes()
                elif resolved.exists():
                    continue
                else:
                    entries[target] = None
            except OSError:
                continue
        return entries or None
