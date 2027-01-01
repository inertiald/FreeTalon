"""Approval gate evidence and callback mixin."""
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


class _GatesMixin:
    def _gate_evidence(self, run_id: str) -> list[str]:
        """Artifact paths and measurement refs supporting a gate packet."""
        evidence: list[str] = []
        run_dir = self._run_store.run_dir(run_id)
        for sub in ("research", "nodes", "sandbox", "gates"):
            folder = run_dir / sub
            if folder.is_dir():
                for found in sorted(folder.rglob("*")):
                    if found.is_file():
                        evidence.append(str(found.relative_to(run_dir)))
                        if len(evidence) >= 10:
                            return evidence
        for measurement in self._run_store.read_measurements(run_id):
            evidence.append(
                f"measurement:{measurement.get('node_id')}:{measurement.get('verdict')}"
            )
        return evidence[:10]

    def _gate_callback_for(self, run_id: str, plan_id: str):
        """Build the executor's gate callback for one run (M4).

        The callback creates a gate packet for an irreversible node and
        returns False, so the executor pauses the node at
        AWAITING_APPROVAL instead of running it. It returns False without
        creating a packet when the same action was already denied in this
        run, or when an identical pending packet already exists.
        """

        def _callback(node: PlanNode) -> bool:
            action = str(node.inputs.get("action") or node.assigned_claw or node.id)
            evidence = self._gate_evidence(run_id)
            packet_hash = compute_packet_hash(action, node.id, dict(node.inputs))
            if packet_hash in self._gate_store.denied_hashes_for_run(run_id):
                self._log(
                    "loop.gate.denied_before",
                    run_id=run_id,
                    node_id=node.id,
                    action=action,
                )
                return False
            for existing in self._gate_store.list_for_run(run_id):
                if existing.node_id == node.id and existing.packet_hash == packet_hash:
                    # The approval is bound to this exact action: an
                    # APPROVED packet with the same hash lets the node run;
                    # a PENDING one means it is already waiting.
                    if existing.status == GateStatus.APPROVED:
                        return True
                    if existing.status == GateStatus.PENDING:
                        return False
            packet = build_packet(
                run_id=run_id,
                plan_id=plan_id,
                node_id=node.id,
                action=action,
                what=node.objective,
                why=f"next step toward: {node.objective}",
                risk=str(node.inputs.get("risk") or "not stated — see evidence"),
                cost=float(node.inputs.get("cost", 0.0)),
                reversible=node.reversible,
                evidence=evidence,
                inputs=dict(node.inputs),
            )
            self._gate_store.create(packet)
            gates_dir = self._run_store.run_dir(run_id) / "gates"
            gates_dir.mkdir(parents=True, exist_ok=True)
            (gates_dir / f"{packet.packet_id}.json").write_text(
                packet.model_dump_json(indent=2), encoding="utf-8"
            )
            self._gate_packets[run_id] = packet.packet_id
            self._log(
                "loop.gate.created",
                run_id=run_id,
                packet_id=packet.packet_id,
                node_id=node.id,
                action=action,
            )
            return False

        return _callback
