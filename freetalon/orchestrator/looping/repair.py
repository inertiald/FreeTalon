"""Critic review, direct repair, and re-briefing mixin."""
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
    missing_declared_files,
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


class _RepairMixin:
    def _critic_review(
        self,
        plan: ExecutionPlan,
        contract: GoalContract,
        critic: CriticSettings,
        *,
        run_id: str,
        version: int,
    ) -> bool:
        """Measure a plan version's write nodes for substance (Track B).

        Returns True when at least one write node was judged hollow:
        each such node is FAILED with a critic measurement recorded
        in the shape the executor records an executed failure in
        (node.measurement set, the measurement appended to the run
        store, the verdict text merged into the node's inputs as
        stderr — so the judge's re-plan brief carries the critic's
        reason as the failure's diagnostics, cycle 5). The version
        then does not execute; the judge treats the verdicts as
        informative failures and re-plans under the existing budget.

        The criterion result is measured=False by design: the
        approach was refused before it ran, so experiment memory
        files the record as a planning-stage rejection (cycle 3's
        stage rule) and the content-blind approach signatures in
        failed_approaches are never poisoned by a content judgment.
        Within the run the discipline is unaffected — the judge's
        delta validation computes failed signatures from the brief's
        failed nodes directly.

        A critic that cannot judge (backend down, verdict
        unparseable) degrades to no-critic: returns False, the
        version executes, and the degradation is audit-logged. The
        second model's availability never blocks the loop.

        A hollow verdict without verbatim evidence is neither of
        those: it is VOID (cycle 16) — the node is treated as
        substantive, the version is not blocked on it, and the
        voiding is audit-logged (loop.critic.voided) with the
        reason the evidence check failed.
        """
        try:
            review = review_write_nodes(plan, contract.objective, critic)
        except Exception as exc:  # noqa: BLE001 - a broken critic degrades
            review = None
            degraded = f"{type(exc).__name__}: {exc}"
        else:
            degraded = review.degraded
        if degraded is not None:
            self._log(
                "loop.critic.degraded",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
                detail=degraded,
            )
            return False
        assert review is not None  # for the type checker; degraded is None here
        if review.verdicts:
            self._log(
                "loop.critic.reviewed",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
                reviewed=len(review.verdicts),
                hollow=len(review.hollow),
            )
        for voided in review.voided:
            self._log(
                "loop.critic.voided",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
                node_id=voided.node_id,
                detail=voided.detail,
            )
        nodes = plan.node_map()
        for verdict in review.hollow:
            node = nodes[verdict.node_id]
            detail = f"critic review (hollow): {verdict.reason}"
            node.status = PlanStatus.FAILED
            node.error = detail
            node.inputs = dict(node.inputs or {})
            node.inputs["stderr"] = detail
            measurement: dict[str, Any] = {
                "node_id": node.id,
                "verdict": VERDICT_FAIL,
                "results": [
                    {
                        "criterion": {"type": "critic_review"},
                        "passed": False,
                        "measured": False,
                        "detail": detail,
                    }
                ],
                "exit_code": None,
                "duration_s": 0.0,
                "metrics": {},
                "envelope_status": "critic",
                "measured_at": datetime.now(UTC).isoformat(),
                "plan_version": version,
            }
            node.measurement = measurement
            self._run_store.append_measurement(run_id, measurement)
            self._log(
                "loop.critic.hollow",
                run_id=run_id,
                plan_id=plan.plan_id,
                version=version,
                node_id=node.id,
                reason=verdict.reason,
            )
        return bool(review.hollow)

    @staticmethod
    def _direct_repair_reprobe(
        clauses: list[dict[str, Any]],
        root: Path,
        target: str,
        baseline: list[dict[str, Any]],
    ) -> Any:
        """The post-patch re-probe hook for one target (build #34).

        The closure the executor calls after a patch is written:
        re-run the contract probes against the patched tree and
        return the flips — measurements of the target file that
        were passing in `baseline` and fail (or vanish) now
        (contract_clauses.probe_flips). The executor's contract
        is that a non-empty return restores the standing bytes,
        so the baseline advances only on a clean re-probe: the
        target's slice is replaced by the fresh measurements,
        and the next obligation is judged against the tree the
        retained patches actually left.
        """

        def _reprobe() -> list[dict[str, Any]]:
            fresh = run_contract_probes(clauses, str(root))
            flips = probe_flips(baseline, fresh, target=target)
            if not flips:
                baseline[:] = [
                    record
                    for record in baseline
                    if record.get("file") != target
                ] + [
                    dict(record)
                    for record in fresh
                    if record.get("file") == target
                ]
            return flips

        return _reprobe

    def _direct_repair_pass(
        self,
        run_id: str,
        plan: ExecutionPlan,
        *,
        parent_version: int,
        failures: list[dict[str, Any]],
        goal_text: str | None,
        declared_targets_all: set[str],
        version_outcomes: dict[int, dict[str, Any]],
        version_measurements_map: dict[int, list[dict[str, Any]]],
        version_probe_results: dict[int, list[dict[str, Any]]],
        version_snapshots: dict[int, dict[str, bytes | None]],
        version_clause_states: dict[int, dict[str, dict[str, Any]]]
        | None = None,
        repair_candidate_versions: set[int],
        lineage_recorder: LineageRecorder | None = None,
    ) -> dict[str, Any] | None:
        """Execute one version's direct repair obligations (build #32).

        Campaign build #32: one repair obligation per diagnosed
        defect, opened straight from the probe failure records —
        the planner is not consulted for creation or execution
        (planner.execute_direct_repair_obligation). Obligations
        run sequentially in defect-id order against the evolving
        live tree: the diagnostic battery's patches were applied
        in sequence to one tree, and a later obligation's model
        sees the file as the earlier obligations left it.

        When at least one obligation changed a file, the repaired
        tree is registered as a CANDIDATE version under the next
        free version number: its targets join the declared set,
        its tree is snapshotted, the contract probes re-run
        against it, and its outcome is recorded with the parent
        version's failed-node / failed-criterion counts INHERITED
        — the repair version executed no plan nodes, so it can
        win selection on probe greens or recency, never on erased
        node failures. The re-plan path skips repair-candidate
        numbers, and a later RETRY re-executes the parent plan
        version without touching the candidate's records. When
        nothing changed there is no candidate, but the
        obligations are still recorded in the lineage.

        Campaign build #33: obligations are grouped into repair
        families — (clause, probe, file), the contract's identity
        for one measured behavior — and executed ONE per family,
        carrying the family's full scope: every record of this
        version's probe run in the family, passing measurements
        included (contract_clauses.repair_family_scope). Arm
        #41's per-record obligations patched one flow at a time
        and oscillated; the family's records are simultaneous
        constraints on shared handling, so the repair is aimed at
        the family, and the executor's outcome is recorded once
        per member defect in the lineage. A defect whose record
        names no file keeps build #32's decline, and one with a
        file but no family key executes alone, as in build #32.

        Campaign build #34: an executed obligation whose file
        the parent version's probe run measured also carries a
        post-patch re-probe hook (see _direct_repair_reprobe).
        A patch that flips a passing measurement fails inside
        the executor and retries there; the candidate registered
        below is still judged by the same full probe run as
        before — the re-probe guards the attempt, the verifier
        still judges the tree.

        Returns {"version", "failures"} for a registered
        candidate (failures = the candidate's own probe
        failures), else None.
        """
        root_value = (plan.metadata or {}).get("repo_root")
        if not failures or not root_value:
            return None
        root = Path(str(root_value))
        by_defect: dict[str, dict[str, Any]] = {}
        for record in failures:
            if not isinstance(record, dict):
                continue
            defect_id = defect_id_for_record(record)
            if defect_id not in by_defect:
                by_defect[defect_id] = record
        # Build #33: group the diagnosed defects into repair
        # families and execute one obligation per family (the
        # docstring above). The scope source is this version's
        # FULL probe results — the passing measurements are half
        # the scope — falling back to the failures themselves
        # when the full set was not recorded.
        all_records = version_probe_results.get(parent_version) or []
        if not all_records:
            all_records = list(failures)
        # Build #34: the re-probe baseline — the parent version's
        # full probe results, advanced by the hook factory to
        # each retained patch's fresh measurements. Clauses ride
        # the plan metadata (the same frozen list
        # _run_contract_probes reads); without them there are no
        # probes to re-run and no hook.
        clauses = clauses_from_metadata(plan.metadata)
        reprobe_baseline: list[dict[str, Any]] = [
            dict(record) for record in all_records
        ]
        families: dict[tuple[str, str, str], list[str]] = {}
        units: list[list[str]] = []
        for defect_id in sorted(by_defect):
            record = by_defect[defect_id]
            target = record.get("file")
            key = (
                repair_family_key(record)
                if isinstance(target, str) and target
                else None
            )
            if key is None:
                units.append([defect_id])
            elif key in families:
                families[key].append(defect_id)
            else:
                families[key] = [defect_id]
                units.append(families[key])
        units.sort(key=lambda member_ids: member_ids[0])
        obligations: list[dict[str, Any]] = []
        changed_targets: list[str] = []
        family_count = 0
        for member_ids in units:
            defect_id = member_ids[0]
            record = by_defect[defect_id]
            target = record.get("file")
            if not isinstance(target, str) or not target:
                # Run-347 slice: a declared_files record names its
                # target in its detail (the missing declared file
                # the plan itself was to create), not in a "file"
                # key -- derive it so the obligation gets its
                # direct repair attempt instead of a no-file decline.
                missing = missing_declared_files(record)
                if len(missing) == 1:
                    target = missing[0]
            if not isinstance(target, str) or not target:
                obligations.append(
                    {
                        "defect_id": defect_id,
                        "clause_id": record.get("clause_id"),
                        "probe": record.get("probe"),
                        "flow": record.get("flow"),
                        "target": None,
                        "source": "direct",
                        "status": "declined",
                        "reason": "no_file_named",
                        "detail": (
                            "the probe record names no file; a "
                            "direct repair patches the file the "
                            "probe implicates, and this record "
                            "implicates none"
                        ),
                        "attempts": [],
                        "changed": False,
                        "before_sha256": None,
                        "after_sha256": None,
                    }
                )
                continue
            key = repair_family_key(record)
            scope = (
                repair_family_scope(all_records, key)
                if key is not None
                else None
            )
            reprobe = (
                self._direct_repair_reprobe(
                    clauses, root, target, reprobe_baseline
                )
                if clauses
                and any(
                    record.get("file") == target
                    for record in reprobe_baseline
                )
                else None
            )
            outcome = execute_direct_repair_obligation(
                defect_id=defect_id,
                record=dict(record),
                target=target,
                repo_root=root,
                goal_text=goal_text,
                scope=scope,
                reprobe=reprobe,
            )
            if len(member_ids) > 1:
                family_count += 1
                outcome["family_primary"] = defect_id
            obligations.append(outcome)
            for member_id in member_ids[1:]:
                member_record = by_defect[member_id]
                member = dict(outcome)
                member["defect_id"] = member_id
                member["clause_id"] = member_record.get("clause_id")
                member["probe"] = member_record.get("probe")
                member["flow"] = member_record.get("flow")
                member["family_primary"] = defect_id
                obligations.append(member)
            if outcome.get("changed") and target not in changed_targets:
                changed_targets.append(target)
        self._log(
            "loop.direct_repair.obligations",
            run_id=run_id,
            version=parent_version,
            obligations=len(obligations),
            families=family_count,
            patched=sum(
                1 for item in obligations if item.get("status") == "patched"
            ),
            exhausted=sum(
                1 for item in obligations if item.get("status") == "exhausted"
            ),
            declined=sum(
                1 for item in obligations if item.get("status") == "declined"
            ),
        )
        if not changed_targets:
            if lineage_recorder is not None:
                lineage_recorder.repair_obligations(
                    None,
                    parent_version=parent_version,
                    obligations=obligations,
                )
            return None
        candidate_version = parent_version + 1
        while (
            candidate_version in version_outcomes
            or candidate_version in repair_candidate_versions
        ):
            candidate_version += 1
        repair_candidate_versions.add(candidate_version)
        for target in changed_targets:
            declared_targets_all.add(target)
        candidate_failures = self._run_contract_probes(
            run_id, plan, candidate_version
        )
        probe_results_now = (plan.metadata or {}).get(
            PROBE_RESULTS_METADATA_KEY
        )
        probe_results_list = (
            probe_results_now if isinstance(probe_results_now, list) else []
        )
        if lineage_recorder is not None:
            lineage_recorder.diagnosis(
                candidate_version, probe_results_list, candidate_failures
            )
        parent_outcome = version_outcomes[parent_version]
        outcome = {
            "version": candidate_version,
            "probe_green": sum(
                1 for record in probe_results_list if record.get("ok")
            ),
            "probe_total": len(probe_results_list),
            "failed_nodes": parent_outcome["failed_nodes"],
            "failed_criteria": parent_outcome["failed_criteria"],
            "source": "direct_repair",
            "parent_version": parent_version,
        }
        version_probe_results[candidate_version] = [
            dict(record) for record in probe_results_list
        ]
        # BACKLOG #161 (F-C): the candidate's own clause accounting
        # -- the parent plan's nodes (the repair executed no plan
        # nodes) judged by the candidate's fresh probe run -- so a
        # shipped repair candidate faces the same shipped-tree
        # premise as any restored version.
        _candidate_clauses = clauses_from_metadata(plan.metadata)
        if _candidate_clauses and version_clause_states is not None:
            version_clause_states[candidate_version] = (
                _clause_state_records(
                    clause_states(
                        _candidate_clauses, plan.nodes, probe_results_list
                    )
                )
            )
        version_measurements_map[candidate_version] = []
        version_outcomes[candidate_version] = outcome
        snapshot = self._snapshot_version_tree(plan, declared_targets_all)
        if snapshot is not None:
            version_snapshots[candidate_version] = snapshot
        if lineage_recorder is not None:
            lineage_recorder.repair_obligations(
                candidate_version,
                parent_version=parent_version,
                obligations=obligations,
            )
            lineage_recorder.version_verified(
                candidate_version, outcome, snapshot
            )
        self._log(
            "loop.direct_repair.candidate",
            run_id=run_id,
            parent_version=parent_version,
            version=candidate_version,
            probe_green=outcome["probe_green"],
            probe_total=outcome["probe_total"],
        )
        return {"version": candidate_version, "failures": candidate_failures}

    def _replan_with_rebrief(
        self,
        replan: Any,
        brief: dict[str, Any],
        judge: Any,
        *,
        run_id: str,
        plan_id: str,
        version: int,
        progressed: bool,
    ) -> tuple[list[Any] | None, str | None]:
        """Call the whole-task re-planner, re-briefing on failure.

        BACKLOG #154 (thread 2 of the #153 diagnosis): at f4b8b61 a
        re-planner failure escalated once and broke the loop while
        the judge's re-plan budget still held unspent units -- run
        2's 22/22 re-plan died judge-inconclusive with
        replans_used=1 of max_replans=3. While budget remains, a
        failed call now spends one further judge re-plan unit, the
        failure rides back into the brief as
        ``replan_failure_feedback`` (the re-brief), and the call is
        retried. When the budget is genuinely exhausted the
        terminal semantics are exactly the pre-#154 ones: the
        caller escalates with "re-planner failed: {exc}" and
        breaks. Returns (new_nodes, None) on success or
        (None, escalation) on terminal failure.
        """
        # BACKLOG #167 (per-branch decide): a brief stamped with a
        # branch id spends its re-brief units from THAT branch's
        # ledger — the terminal test and the charge are the
        # branch's, so one branch's failing re-planner cannot spend
        # a sibling's budget. An unstamped brief keeps the pre-#167
        # run-wide accounting exactly.
        branch_key = brief.get("branch_id")
        while True:
            try:
                return replan(brief), None
            except Exception as exc:  # noqa: BLE001 - re-planner failure escalates
                # BACKLOG #124C: a terminal re-plan rejection must
                # land in planner_attempts.jsonl.
                try:
                    _record_planner_attempt(phase="replan_skeleton", attempt=0, outcome="rejected", response_text="", errors=[f"terminal re-plan failure: {exc}"])
                except Exception:  # noqa: BLE001 -- observability never fails a run
                    pass
                # Delta pass-2 build (2026-12-19) slice 2: a terminal
                # re-plan failure's delta_recovery accounting (set as
                # an exception attribute by attach_delta_accounting)
                # is serialized to the audit log here, the one
                # consumer that sees every terminal re-plan failure.
                _delta_recovery = getattr(exc, "delta_recovery", None)
                if isinstance(_delta_recovery, dict):
                    self._log(
                        "loop.replan.delta_recovery",
                        run_id=run_id,
                        plan_id=plan_id,
                        version=version,
                        delta_recovery=_delta_recovery,
                    )
                if _replan_repetition_failure(exc):
                    # QUEUE #178: degeneration concludes this
                    # re-plan; no re-brief unit is spent re-asking
                    # the identical prompt (see the helper above).
                    return None, f"re-planner failed: {exc}"
                if _is_localized_blocked(exc):
                    # Run-scoped blocked (2026-12-18): the ledger
                    # has closed this route for the run; no re-brief
                    # unit is spent and no further planning call is
                    # made for this branch. The "blocked:" prefix
                    # lets the caller close the branch with the
                    # blocked classification (see
                    # _replan_failure_class).
                    return None, f"blocked: re-planner failed: {exc}"
                if branch_key is not None:
                    if (
                        judge.replans_by_branch.get(branch_key, 0)
                        >= judge.budget.max_replans
                    ):
                        return None, f"re-planner failed: {exc}"
                    if judge.replans_used >= getattr(
                        judge, "run_wide_replan_cap", judge.budget.max_replans
                    ):
                        # QUEUE W W2: the run-wide cap binds the
                        # re-brief too — a sibling's spend ends this
                        # branch's re-asks; no further model call is
                        # bought with a spent run-wide budget.
                        return None, f"re-planner failed: {exc}"
                    judge.charge_branch_replan(branch_key)
                    judge.progress.note_branch_replan(branch_key, progressed)
                elif judge.replans_used >= getattr(
                    judge, "run_wide_replan_cap", judge.budget.max_replans
                ):
                    return None, f"re-planner failed: {exc}"
                else:
                    judge.replans_used += 1
                judge.progress.note_replan(progressed)
                brief["replan_failure_feedback"] = (
                    f"the previous re-plan attempt in this run failed: {exc}; "
                    "answer the brief again, taking that failure as feedback"
                )
                self._log(
                    "loop.replan.rebrief",
                    run_id=run_id,
                    plan_id=plan_id,
                    version=version,
                    replans_used=judge.replans_used,
                    max_replans=judge.budget.max_replans,
                    failure=str(exc),
                )
