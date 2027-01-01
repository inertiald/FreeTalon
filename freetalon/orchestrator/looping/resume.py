"""Resume and run-state reconciliation mixin."""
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

from .persistence import _resume_bundle

class _ResumeMixin:
    def resume_run(
        self,
        run_id: str,
        plan_id: str,
        contract: GoalContract,
        *,
        replan_fn: ReplanFn | None = None,
        input_decisions: dict[str, dict[str, Any]] | None = None,
    ) -> RunResult:
        """Resume a run, from its persisted record when it has one.

        BACKLOG #167 step 3 (blocked-branch design §4), generalizing
        the M4 gate resume. A run with a run_state.json resumes from
        the record alone: the judge and the loop's bookkeeping are
        restored — no version reset, no fresh budget — the record
        is reconciled against what is actually on disk (gate
        packets, plan version files, the workspace tree), and every
        parked branch's resume condition is checked. An approved
        gate packet whose hash still matches un-parks its node; a
        denied, expired, or voided approval fails its node honestly
        and is never re-asked; an external-input park un-parks when
        the caller supplies the input as a recorded decision
        (``input_decisions``, keyed by node id, each entry carrying
        decided_by / decided_at / note in the gate decision's
        shape). Branches whose condition is not met stay parked —
        if nothing can proceed, the call raises, the way a
        still-pending packet raises today. A run with no
        run_state.json (it predates the record) takes the original
        gate-only path unchanged; a finished run with nothing
        parked raises and changes nothing.
        """
        plan = self._store.load(plan_id)
        if plan is None:
            raise ValueError(f"plan {plan_id!r} not found in store.")
        state = self._run_store.read_run_state(run_id)
        if state is None:
            return self._resume_gate_only(
                run_id, plan_id, plan, contract, replan_fn=replan_fn
            )
        return self._resume_from_state(
            run_id,
            plan_id,
            plan,
            contract,
            state,
            replan_fn=replan_fn,
            input_decisions=input_decisions or {},
        )

    def _resume_gate_only(
        self,
        run_id: str,
        plan_id: str,
        plan: ExecutionPlan,
        contract: GoalContract,
        *,
        replan_fn: ReplanFn | None = None,
    ) -> RunResult:
        """The original M4 gate resume, kept for runs with no
        run_state.json (they predate the record): the plan's only
        resumable state is a node paused at its gate, handled
        exactly as before step 3.

        Approved: the node returns to READY and the run continues.
        Denied or expired: the node fails honestly (deny on
        timeout), the denial is recorded in experiment memory, and
        the run ends without re-asking. A packet whose hash no
        longer matches the node is void — the action changed, so
        the approval does not apply.
        """
        awaiting = [n for n in plan.nodes if n.status == PlanStatus.AWAITING_APPROVAL]
        if not awaiting:
            raise ValueError(f"plan {plan_id!r} has no node awaiting approval.")
        node = awaiting[0]
        packets = [
            pkt
            for pkt in self._gate_store.list_for_run(run_id)
            if pkt.node_id == node.id
        ]
        if not packets:
            raise ValueError(f"no gate packet for node {node.id!r} in run {run_id!r}.")
        packet = packets[-1]
        if packet.status == GateStatus.PENDING:
            raise ValueError(f"gate packet {packet.packet_id} is still pending.")
        started = time.monotonic()
        started_at = datetime.now(UTC).isoformat()
        if packet.status == GateStatus.APPROVED:
            current = compute_packet_hash(packet.action, node.id, dict(node.inputs))
            if current != packet.packet_hash:
                node.status = PlanStatus.FAILED
                node.error = (
                    "gate packet no longer matches the node (action or inputs"
                    " changed); approval void"
                )
                self._store.save(plan)
                return self._finish_run(
                    run_id,
                    plan,
                    contract,
                    version=1,
                    attempts=[],
                    decision_history=[
                        {
                            "version": 1,
                            "decision": "escalate",
                            "reason": "gate packet hash mismatch — approval void",
                        }
                    ],
                    escalation="gate packet hash mismatch — approval void",
                    started=started,
                    started_at=started_at,
                )
            node.status = PlanStatus.READY
            node.error = None
            self._store.save(plan)
            self._log(
                "loop.gate.approved",
                run_id=run_id,
                packet_id=packet.packet_id,
                node_id=node.id,
            )
            return self.run_plan(plan, contract, run_id=run_id, replan_fn=replan_fn)
        # DENIED or EXPIRED: deny on timeout is a denial.
        reason = (
            f"gate denied by {packet.decided_by}"
            if packet.status == GateStatus.DENIED
            else "gate expired without a decision (deny on timeout)"
        )
        node.status = PlanStatus.FAILED
        node.error = reason
        node.measurement = {
            "node_id": node.id,
            "verdict": VERDICT_FAIL,
            "detail": reason,
            "plan_version": 1,
        }
        self._store.save(plan)
        self._record_experiments(
            run_id,
            goal_key_for(contract.objective),
            plan.intent.project_type,
            [node],
            [node.measurement],
            "ESCALATE",
        )
        self._log(
            "loop.gate.denied",
            run_id=run_id,
            packet_id=packet.packet_id,
            node_id=node.id,
            reason=reason,
        )
        return self._finish_run(
            run_id,
            plan,
            contract,
            version=1,
            attempts=[],
            decision_history=[
                {"version": 1, "decision": "escalate", "reason": reason}
            ],
            escalation=reason,
            started=started,
            started_at=started_at,
        )

    def _resume_version_base(
        self, run_id: str, recorded_version: int
    ) -> tuple[int, list[str]]:
        """Reconcile the recorded version against the plan files.

        The continuation never reuses a plan version number whose
        file already exists: when the run directory holds a plan
        version beyond the record (the loop wrote the version and
        died before its next persist), the disk version is adopted
        as the base — the state-store plan is that version's plan,
        and the counters restore conservatively from the record.
        When the recorded version's own file is missing, the
        state-store plan still governs; the gap is recorded, not
        papered over.
        """
        corrections: list[str] = []
        run_dir = self._run_store.run_dir(run_id)
        on_disk: list[int] = []
        for found in run_dir.glob("plan-v*.json"):
            stem = found.name[len("plan-v") : -len(".json")]
            if stem.isdigit():
                on_disk.append(int(stem))
        base = recorded_version
        if on_disk and max(on_disk) > recorded_version:
            base = max(on_disk)
            corrections.append(
                f"run_state records version {recorded_version} but "
                f"plan-v{base:03d}.json exists on disk; the disk "
                "version is adopted as the continuation base and "
                "the counters restore conservatively from the record"
            )
        if on_disk and recorded_version not in on_disk:
            corrections.append(
                f"plan-v{recorded_version:03d}.json named by run_state "
                "is missing from the run directory; the state-store "
                "plan governs"
            )
        return base, corrections

    def _reconcile_resume_plan(
        self, plan: ExecutionPlan
    ) -> list[str]:
        """Reconcile the loaded plan against the workspace on disk.

        Corrections, each recorded and returned:

        - a node left RUNNING died mid-flight with its process; it
          is returned to a runnable state through the loop's own
          _reset_nodes, because parking happens only at pass
          boundaries — no live execution can own it now;
        - a COMPLETED node whose declared write targets or
          criteria-referenced files have vanished from the tree
          while the run sat is reset the same way: its completion
          evidence is gone, so it re-runs (the design's
          stale-evidence rule). Presence is all the record can
          check — version tree snapshots persist only at shipping
          settlement, so a changed-but-present file is beyond this
          check and is left to the contract probes;
        - a declared write target of a node that never completed
          is present on disk anyway: the appearance is recorded,
          never trusted — presence is not verification, and the
          node still runs when its turn comes.
        """
        corrections: list[str] = []
        running = [
            n.id for n in plan.nodes if n.status == PlanStatus.RUNNING
        ]
        if running:
            self._reset_nodes(plan, running)
            for node_id in running:
                corrections.append(
                    f"node {node_id} stood RUNNING when the previous "
                    "process died; returned to READY to re-run"
                )
        root_value = (plan.metadata or {}).get("repo_root")
        root = Path(str(root_value)) if root_value else None

        def _present(path_text: str) -> bool | None:
            candidate = Path(path_text)
            if root is not None and not candidate.is_absolute():
                candidate = root / candidate
            try:
                return candidate.is_file()
            except OSError:
                return None

        for node in plan.nodes:
            targets = list(write_targets_for_node(node))
            if node.status == PlanStatus.COMPLETED:
                referenced = list(targets)
                for criterion in node.criteria or []:
                    if isinstance(criterion, dict) and isinstance(
                        criterion.get("path"), str
                    ):
                        referenced.append(str(criterion["path"]))
                missing = [
                    target
                    for target in dict.fromkeys(referenced)
                    if _present(target) is False
                ]
                if missing:
                    self._reset_nodes(plan, [node.id])
                    corrections.append(
                        f"node {node.id} stood COMPLETED but its "
                        "recorded files are missing from the tree "
                        f"({', '.join(missing)}); reset to re-run"
                    )
            elif targets:
                appeared = [
                    target for target in targets if _present(target) is True
                ]
                if appeared:
                    corrections.append(
                        f"files declared by node {node.id}, which "
                        "never completed, are present on disk anyway "
                        f"({', '.join(appeared)}); recorded, not "
                        "trusted — the node still runs"
                    )
        return corrections

    def _resume_gate_park(
        self,
        run_id: str,
        plan: ExecutionPlan,
        node: PlanNode,
        park: dict[str, Any],
        contract: GoalContract,
        base_version: int,
        corrections: list[str],
    ) -> tuple[str, str | None, str | None]:
        """Check one approval park against the gate store (disk).

        Returns (outcome, stamp, reason): "unparked" when the
        approval stands and the node is READY again; "parked" when
        the packet is still pending; "terminal" when the branch
        closes here — denied, expired, void, or unrecoverable —
        with the branch-cause stamp and the honest reason.
        """
        ref = park.get("resume_ref")
        packet = self._gate_store.get(str(ref)) if ref else None
        if packet is None:
            packets = [
                pkt
                for pkt in self._gate_store.list_for_run(run_id)
                if pkt.node_id == node.id
            ]
            packet = packets[-1] if packets else None
            if packet is not None and ref:
                corrections.append(
                    f"gate packet {ref} recorded for node {node.id} "
                    "is absent from the gate store; the node's "
                    f"latest packet {packet.packet_id} governs"
                )
        if packet is None:
            reason = (
                f"gate packet {ref} recorded at park time is missing "
                "from the gate store; the approval is unrecoverable"
                if ref
                else f"no gate packet exists for node {node.id}; "
                "the approval is unrecoverable"
            )
            node.status = PlanStatus.FAILED
            node.error = reason
            plan.touch()
            return ("terminal", "approval_void", reason)
        if packet.status == GateStatus.PENDING:
            return (
                "parked",
                None,
                f"gate packet {packet.packet_id} is still pending",
            )
        if packet.status == GateStatus.APPROVED:
            current = compute_packet_hash(
                packet.action, node.id, dict(node.inputs)
            )
            if current != packet.packet_hash:
                node.status = PlanStatus.FAILED
                node.error = (
                    "gate packet no longer matches the node (action or "
                    "inputs changed); approval void"
                )
                plan.touch()
                self._log(
                    "loop.gate.void",
                    run_id=run_id,
                    packet_id=packet.packet_id,
                    node_id=node.id,
                )
                return (
                    "terminal",
                    "approval_void",
                    "gate packet hash mismatch — approval void",
                )
            node.status = PlanStatus.READY
            node.error = None
            node.park_reason = None
            plan.touch()
            self._gate_packets[run_id] = packet.packet_id
            self._log(
                "loop.gate.approved",
                run_id=run_id,
                packet_id=packet.packet_id,
                node_id=node.id,
            )
            return ("unparked", None, None)
        # DENIED or EXPIRED: deny on timeout is a denial. The node
        # fails honestly, the denial is recorded in experiment
        # memory, and the question is never re-asked.
        reason = (
            f"gate denied by {packet.decided_by}"
            if packet.status == GateStatus.DENIED
            else "gate expired without a decision (deny on timeout)"
        )
        node.status = PlanStatus.FAILED
        node.error = reason
        node.measurement = {
            "node_id": node.id,
            "verdict": VERDICT_FAIL,
            "detail": reason,
            "plan_version": base_version,
        }
        plan.touch()
        self._record_experiments(
            run_id,
            goal_key_for(contract.objective),
            plan.intent.project_type,
            [node],
            [node.measurement],
            "ESCALATE",
        )
        self._log(
            "loop.gate.denied",
            run_id=run_id,
            packet_id=packet.packet_id,
            node_id=node.id,
            reason=reason,
        )
        return ("terminal", "gate_denied", reason)

    @staticmethod
    def _resume_input_park(
        node: PlanNode,
        park: dict[str, Any],
        input_decisions: dict[str, dict[str, Any]],
        used_inputs: dict[str, dict[str, Any]],
    ) -> tuple[str, str | None, str | None]:
        """Check one external-input park against the caller's
        recorded decisions. No decision for the node — the branch
        stays parked; silence is not an input. A supplied decision
        is recorded (who, when, the note) and the node returns to
        DRAFT, so the executor re-resolves whatever it was waiting
        on rather than trusting that it now exists."""
        decision = input_decisions.get(node.id)
        if decision is None:
            return (
                "parked",
                None,
                f"node {node.id} still waits on external input: "
                f"{park.get('needed_what') or node.park_reason or 'external input'}",
            )
        used_inputs[node.id] = {
            "decided_by": decision.get("decided_by"),
            "decided_at": decision.get("decided_at")
            or datetime.now(UTC).isoformat(),
            "note": decision.get("note"),
        }
        node.status = PlanStatus.DRAFT
        node.error = None
        node.park_reason = None
        return ("unparked", None, None)

    @staticmethod
    def _release_waiting(plan: ExecutionPlan) -> list[str]:
        """Return WAITING nodes whose dependencies now stand clear
        to DRAFT, transitively. A resumed branch's remainder waits
        on the parked node, not on the resume itself: as ancestors
        clear, dependents become ordinary un-run nodes again. A
        node whose dependency is absent from the plan, or still
        parked or failed, keeps waiting."""
        node_map = plan.node_map()
        released: list[str] = []
        changed = True
        while changed:
            changed = False
            for node in plan.nodes:
                if node.status != PlanStatus.WAITING:
                    continue
                deps = [node_map.get(dep_id) for dep_id in node.depends_on]
                if all(
                    dep is not None
                    and dep.status
                    in (
                        PlanStatus.COMPLETED,
                        PlanStatus.DRAFT,
                        PlanStatus.READY,
                    )
                    for dep in deps
                ):
                    node.status = PlanStatus.DRAFT
                    node.park_reason = None
                    released.append(node.id)
                    changed = True
        if released:
            plan.touch()
        return released

    def _resume_from_state(
        self,
        run_id: str,
        plan_id: str,
        plan: ExecutionPlan,
        contract: GoalContract,
        state: dict[str, Any],
        *,
        replan_fn: ReplanFn | None,
        input_decisions: dict[str, dict[str, Any]],
    ) -> RunResult:
        """The generalized resume (BACKLOG #167 step 3).

        Order matters: reconcile the record against disk first,
        then check each parked branch's resume condition against
        the reconciled plan, then re-enter the loop as a
        continuation version — or, when a gate decision closed
        every branch that could move, finish honestly with the
        record refreshed.
        """
        if state.get("schema") != 1:
            raise ValueError(
                f"run {run_id!r} has run_state schema "
                f"{state.get('schema')!r}; this resume reads schema 1."
            )
        if state.get("plan_id") not in (None, plan_id):
            raise ValueError(
                f"run_state for run {run_id!r} records plan "
                f"{state.get('plan_id')!r}, not {plan_id!r}."
            )
        started = time.monotonic()
        bundle = _resume_bundle(state)
        corrections: list[str] = []
        base_version, version_corrections = self._resume_version_base(
            run_id, bundle["version"]
        )
        corrections.extend(version_corrections)
        bundle["version"] = base_version
        bundle["judge"] = Judge.from_snapshot(
            contract.budget,
            bundle["judge_snapshot"],
            current_version=base_version,
        )
        corrections.extend(self._reconcile_resume_plan(plan))

        # The resume conditions, from the record's park entries —
        # plus any node the plan shows parked with no record entry
        # (the previous process died between the executor's save
        # and the loop's persist, so the park was never recorded).
        registry = build_registry(plan)
        node_map = plan.node_map()
        parks: list[tuple[str, dict[str, Any]]] = []
        covered: set[str] = set()
        for record in state.get("branches") or []:
            for park in record.get("parks") or []:
                parks.append((str(record.get("branch_id")), park))
                covered.add(str(park.get("node_id")))
        for node in plan.nodes:
            if node.id in covered or node.status not in (
                PlanStatus.AWAITING_APPROVAL,
                PlanStatus.PARKED,
            ):
                continue
            cause = (
                "awaiting_approval"
                if node.status == PlanStatus.AWAITING_APPROVAL
                else "external_input"
            )
            parks.append(
                (
                    registry.branch_key(node.id),
                    {
                        "node_id": node.id,
                        "cause": cause,
                        "resume_ref": None,
                        "needed_what": node.park_reason or cause,
                    },
                )
            )
            corrections.append(
                f"node {node.id} stands {node.status.value} in the "
                "plan with no park record in run_state; its resume "
                "condition is checked from the plan and the stores "
                "directly"
            )

        if not parks:
            if state.get("finished"):
                # The no-op: a finished run with nothing parked has
                # nothing to resume. Refuse, and change nothing.
                raise ValueError(
                    f"run {run_id!r} is already finished; "
                    "nothing to resume."
                )
            # A run killed mid-flight, before any park: the
            # reconciliation above already returned its mid-flight
            # nodes to a runnable state; re-enter and let the loop
            # continue from the restored record.
            bundle["decision_history"].append(
                {
                    "version": base_version + 1,
                    "decision": "resume",
                    "reason": (
                        "resume after the previous process died "
                        "mid-flight; no branch was parked"
                    ),
                    "failure_class": "",
                    "branch_id": None,
                    "branch_ids": [],
                    "reconciliation": corrections,
                }
            )
            self._store.save(plan)
            return self.run_plan(
                plan,
                contract,
                run_id=run_id,
                replan_fn=replan_fn,
                _resume_state=bundle,
            )

        unparked: list[str] = []
        terminal: list[tuple[str, str, str]] = []
        still_waiting: list[str] = []
        acted_branches: set[str] = set()
        used_inputs: dict[str, dict[str, Any]] = {}
        for branch_id, park in parks:
            node_id = str(park.get("node_id"))
            node = node_map.get(node_id)
            if node is None:
                corrections.append(
                    f"park record for node {node_id} (branch "
                    f"{branch_id}) names a node absent from the "
                    "current plan; the record is dropped and the "
                    "plan governs"
                )
                continue
            if node.status not in (
                PlanStatus.AWAITING_APPROVAL,
                PlanStatus.PARKED,
            ):
                corrections.append(
                    f"park record for node {node_id} is stale: the "
                    f"node now stands {node.status.value} in the "
                    "plan, which governs"
                )
                continue
            if node.status == PlanStatus.AWAITING_APPROVAL:
                outcome, stamp, reason = self._resume_gate_park(
                    run_id,
                    plan,
                    node,
                    park,
                    contract,
                    base_version,
                    corrections,
                )
            else:
                outcome, stamp, reason = self._resume_input_park(
                    node, park, input_decisions, used_inputs
                )
            acted_branches.add(branch_id)
            if outcome == "unparked":
                unparked.append(node_id)
            elif outcome == "terminal":
                assert stamp is not None and reason is not None
                terminal.append((node_id, stamp, reason))
            else:
                still_waiting.append(
                    reason or f"node {node_id} still parked"
                )

        if unparked:
            released = self._release_waiting(plan)
            summary_bits = [f"resumed nodes {sorted(unparked)}"]
            if released:
                summary_bits.append(
                    f"dependents returned to draft: {sorted(released)}"
                )
            if terminal:
                summary_bits.append(
                    "branches closed by a gate decision: "
                    + ", ".join(node_id for node_id, _, _ in terminal)
                )
            if still_waiting:
                summary_bits.append(
                    "still parked: " + "; ".join(still_waiting)
                )
            bundle["decision_history"].append(
                {
                    "version": base_version + 1,
                    "decision": "resume",
                    "reason": "resume: " + "; ".join(summary_bits),
                    "failure_class": "",
                    "branch_id": None,
                    "branch_ids": sorted(acted_branches),
                    "reconciliation": corrections,
                    "input_decisions": used_inputs,
                }
            )
            self._store.save(plan)
            return self.run_plan(
                plan,
                contract,
                run_id=run_id,
                replan_fn=replan_fn,
                _resume_state=bundle,
            )

        if terminal:
            # Nothing un-parked and at least one branch closed by a
            # gate decision: finish honestly, with the record
            # refreshed from the restored accumulators (the old
            # resume's finishes never rewrote run_state.json — the
            # step-2 known limit this closes).
            reason = "; ".join(
                f"node {node_id}: {text}"
                for node_id, _, text in terminal
            )
            bundle["decision_history"].append(
                {
                    "version": base_version,
                    "decision": "resume",
                    "reason": "resume: " + reason,
                    "failure_class": "",
                    "branch_id": None,
                    "branch_ids": sorted(acted_branches),
                    "reconciliation": corrections,
                    "input_decisions": used_inputs,
                }
            )
            bundle["decision_history"].append(
                {
                    "version": base_version,
                    "decision": "escalate",
                    "reason": reason,
                }
            )
            self._store.save(plan)
            self._persist_run_state(
                run_id,
                judge=bundle["judge"],
                plan=plan,
                version=base_version,
                attempts=bundle["attempts"],
                decision_history=bundle["decision_history"],
                version_outcomes=bundle["version_outcomes"],
                version_probe_results=bundle["version_probe_results"],
                declared_targets_all=bundle["declared_targets_all"],
                repair_candidate_versions=bundle[
                    "repair_candidate_versions"
                ],
                branch_records=bundle["branch_records"],
                branch_causes=bundle["branch_causes"],
                park_first_seen=bundle["park_first_seen"],
                started_at=bundle["started_at"],
                finished=True,
                terminal_stamp=(terminal[0][1], reason),
            )
            return self._finish_run(
                run_id,
                plan,
                contract,
                version=base_version,
                attempts=bundle["attempts"],
                decision_history=bundle["decision_history"],
                escalation=reason,
                started=started,
                started_at=bundle["started_at"],
            )

        # Nothing could proceed: every condition is still unmet.
        # Silence is not an input — raise, the way a still-pending
        # packet raises in the gate-only path.
        raise ValueError(
            f"run {run_id!r} cannot resume yet: "
            + "; ".join(still_waiting)
        )
