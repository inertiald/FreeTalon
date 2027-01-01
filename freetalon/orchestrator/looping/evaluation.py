"""Goal evaluation, verdict seam resolution, shipping, and run finish mixin."""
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


class _EvaluationMixin:
    def _finish_run(
        self,
        run_id: str,
        plan: ExecutionPlan,
        contract: GoalContract,
        *,
        version: int,
        attempts: list[dict[str, Any]],
        decision_history: list[dict[str, Any]],
        escalation: str | None,
        started: float,
        started_at: str,
        shipping: dict[str, Any] | None = None,
        lineage_recorder: LineageRecorder | None = None,
        prior_verified_clause_ids: set[str] | None = None,
        prior_clause_evidence: dict[str, dict[str, Any]] | None = None,
        unresolved_behavioural_timeouts: list[str] | None = None,
        version_clause_states: dict[int, dict[str, dict[str, Any]]]
        | None = None,
    ) -> RunResult:
        """Evaluate the goal, write the summary, and build the result."""
        measurements = self._run_store.read_measurements(run_id)
        if not measurements:
            measurements = [n.measurement for n in plan.nodes if n.measurement]

        elapsed_s = time.monotonic() - started
        # BACKLOG #161 (F-C): when shipping restored an earlier
        # version's tree, the shipped tree is that version's, not
        # the final plan's -- resolve its recorded clause
        # accounting so the verdict's override premise is checked
        # against the tree that actually ships. No restore (or a
        # finish path that never settled shipping) leaves both
        # None and the premise exactly as before.
        _shipped_clause_states: dict[str, dict[str, Any]] | None = None
        _shipped_version: int | None = None
        if shipping is not None and shipping.get("restored"):
            _sv = shipping.get("shipped_version")
            if isinstance(_sv, int) and _sv != version:
                _shipped_version = _sv
                if version_clause_states is not None:
                    _shipped_clause_states = version_clause_states.get(_sv)
        goal_verdict, goal_detail = self._evaluate_goal(
            contract,
            plan,
            measurements,
            elapsed_s,
            escalation,
            prior_verified_clause_ids=prior_verified_clause_ids,
            prior_clause_evidence=prior_clause_evidence,
            unresolved_behavioural_timeouts=unresolved_behavioural_timeouts,
            shipped_clause_states=_shipped_clause_states,
            shipped_version=_shipped_version,
        )
        # QUEUE W W1 (2026-12-29): verdict-seam reachability. The
        # calibrated pass at screening/failure_visibility.py:548
        # (verdict_seam_resolution, routed from
        # completion_verdict_for_record at :387) had no production
        # caller -- the held-out driver populated only
        # failure_record_fragment + label_flag_for_record, and this
        # finish path never called it -- so a process-terminal run
        # (run 224's shape) ended INCONCLUSIVE without its shipped
        # tree ever getting the verification pass. A gate-unresolved
        # finish is exempt: its INCONCLUSIVE is forced below, by
        # design, because verification never ran at all.
        # W4 Slice B (2026-12-30): the gate also fires on
        # VERDICT_PARTIAL. Runs 236/240 ended PARTIAL -- one
        # clause failed in-loop, the rest verified/unverified --
        # over a process-terminal escalation, and the
        # INCONCLUSIVE-only gate stranded them one step before
        # the seam (no loop.verdict_seam.* event in either audit
        # log; PARTIAL mapped straight to PlanStatus.FAILED over
        # a 17/17 suite). verdict_seam_resolution itself decides
        # whether the ending is process-terminal (_is_process_
        # terminal: PARTIAL counts only with a process-terminal
        # failure classification); a non-terminal PARTIAL comes
        # back with verification_invoked False and the standing
        # verdict untouched, so genuine partials are unchanged.
        # W4 Slice B fix (2026-12-30): exempt a PARTIAL whose
        # shipping restored an earlier version. _shipped_version
        # is set only when shipping recorded a restore and the
        # shipped version differs from the final version, so a
        # PARTIAL with _shipped_version set describes the final
        # version while the shipped tree is the earlier one --
        # probing that restored (all-green) tree must not
        # overwrite the PARTIAL with PASS (build18 pin). Seam on
        # PARTIAL applies only when the shipped tree is the
        # final version tree (runs 236/240 shape).
        _partial_restored = (
            goal_verdict == VERDICT_PARTIAL and _shipped_version is not None
        )
        if (
            goal_verdict in (VERDICT_INCONCLUSIVE, VERDICT_PARTIAL)
            and not _partial_restored
            and not any(
                n.status == PlanStatus.AWAITING_APPROVAL for n in plan.nodes
            )
        ):
            goal_verdict, goal_detail = self._resolve_verdict_seam(
                run_id,
                plan,
                goal_verdict,
                goal_detail,
                escalation,
                decision_history,
            )
        # BACKLOG #141 (from the #140 diagnosis): a gate pause
        # that reaches _finish_run is finishing in this call --
        # resume is a separate entry point that reloads the plan
        # from the store, and the stored plan / plan.nodes keep
        # their AWAITING_APPROVAL state for exactly that path
        # (the #90 reconciliation below already exempts it).
        # What changes here is only the finished call's own
        # record: its terminal label is the distinct terminal
        # "gate_unresolved" (never the non-terminal
        # AWAITING_APPROVAL), and its verdict is the existing
        # judge-inconclusive classification, since verification
        # never completed.
        # Only a node still paused at a gate counts: resume_run's
        # denied/void finishes reach here with the plan status
        # still AWAITING_APPROVAL but the node already FAILED --
        # those are honest FAIL finishes, not gate_unresolved.
        gate_unresolved = any(
            n.status == PlanStatus.AWAITING_APPROVAL for n in plan.nodes
        )
        terminal_status = (
            "gate_unresolved" if gate_unresolved else None
        )
        if gate_unresolved:
            marker = (
                "gate_unresolved: run finished without a gate "
                "decision; terminal label is gate_unresolved, "
                "not awaiting_approval"
            )
            if goal_verdict != VERDICT_INCONCLUSIVE:
                goal_verdict = VERDICT_INCONCLUSIVE
                goal_detail = f"{goal_detail} \u2014 {marker}"
            elif "gate_unresolved" not in goal_detail:
                goal_detail = f"{goal_detail} \u2014 {marker}"
        # BACKLOG #90: the terminal plan status follows the judged
        # verdict -- the run's checks -- not the raw executor status
        # of the last (often partial delta) version. Before this, a
        # run could end PARTIAL with plan COMPLETED, or PASS its
        # clause verification with plan FAILED, and every consumer
        # of the run record read the stale label. UNMEASURABLE is
        # not a check outcome (a gate pause, a missing measure), so
        # it leaves the status exactly as it was.
        reconciled = _STATUS_FOR_VERDICT.get(goal_verdict)
        # Verdict layer (2026-12-27): the reconciliation is
        # emitted on EVERY finish, including no-change. The
        # silent copy is how FAILED-at-full-score divergences
        # hid: four measured runs carried no reconciled event
        # because the executor status already equalled the
        # mapped verdict status.
        _reconcile_applies = (
            reconciled is not None
            and plan.status != reconciled
            and plan.status != PlanStatus.AWAITING_APPROVAL
        )
        self._log(
            "loop.plan_status.reconciled",
            run_id=run_id,
            plan_id=plan.plan_id,
            from_status=plan.status.value,
            to_status=(
                reconciled.value if _reconcile_applies else plan.status.value
            ),
            applied=_reconcile_applies,
            goal_verdict=goal_verdict,
            shipped_version=(
                shipping.get("shipped_version") if shipping else None
            ),
        )
        if _reconcile_applies:
            plan.status = reconciled
            plan.touch()
            self._store.save(plan)
        if terminal_status is None:
            terminal_status = plan.status.value
        # BACKLOG #167 step 5: the operator message is rendered
        # from the persisted branch record — run_state.json,
        # which every finish path rewrites (finished=True)
        # immediately before this call — never narrated from
        # the loop's live memory. Reading it back from the
        # store is deliberate: the message provably comes from
        # the file alone. A run whose branches all completed
        # (and no stand-in in force) renders no message; the
        # M4 gate-only resume path has no state file and is
        # unchanged.
        operator_message: str | None = None
        try:
            operator_message = render_operator_message(
                self._run_store.read_run_state(run_id)
            )
        except Exception:  # noqa: BLE001 - the message never fails a run
            self._log(
                "loop.operator_message.failed", run_id=run_id
            )
            operator_message = None
        if operator_message is not None:
            self._run_store.write_operator_message(
                run_id, operator_message
            )
        summary_path = str(
            self._write_summary(
                run_id,
                plan,
                contract,
                measurements,
                goal_verdict,
                goal_detail,
                started_at,
                elapsed_s,
                plan_versions=version,
                attempts=attempts,
                decision_history=decision_history,
                escalation=escalation,
                shipping=shipping,
                terminal_status=terminal_status,
                operator_message=operator_message,
            )
        )
        self._log(
            "loop.run.finished",
            run_id=run_id,
            plan_id=plan.plan_id,
            goal_verdict=goal_verdict,
            elapsed_s=round(elapsed_s, 3),
        )
        if lineage_recorder is not None:
            # Campaign build #29: assemble the run's lineage record
            # (lineage.json + lineage.md) from everything the stage
            # hooks streamed in. Every run that reaches a finish —
            # terminal, escalated, or planning-failed — lands here.
            lineage_recorder.finish(
                shipping=shipping,
                escalation=escalation,
                decision_history=decision_history,
                attempts=attempts,
                goal_verdict=goal_verdict,
                goal_detail=goal_detail,
                plan_versions=version,
            )
        return RunResult(
            run_id=run_id,
            plan=plan,
            contract=contract,
            measurements=measurements,
            goal_verdict=goal_verdict,
            goal_detail=goal_detail,
            elapsed_s=elapsed_s,
            summary_path=summary_path,
            plan_versions=version,
            attempts=attempts,
            escalation=escalation,
            operator_message=operator_message,
            decision_history=decision_history,
            gate_packet_id=self._gate_packets.get(run_id),
            shipped_version=(
                shipping.get("shipped_version") if shipping is not None else None
            ),
            shipping=shipping,
            terminal_status=terminal_status,
        )

    def _settle_shipping(
        self,
        run_id: str,
        plan: ExecutionPlan,
        *,
        version_outcomes: dict[int, dict[str, Any]],
        version_measurements_map: dict[int, list[dict[str, Any]]],
        version_probe_results: dict[int, list[dict[str, Any]]],
        version_snapshots: dict[int, dict[str, bytes | None]],
        final_version: int,
        lineage_recorder: LineageRecorder | None = None,
    ) -> dict[str, Any]:
        """Rank the versions, ship the best one's tree, record it.

        Campaign build #18. Called only at a terminal finish with
        two or more executed versions. The rank order is
        _version_rank_key (probe flows green, failed nodes, failed
        measured criteria, recency). When the best version is not
        the final one and its snapshot exists, exactly the
        snapshot's manifest entries are restored into the
        workspace: present targets are rewritten with the
        snapshot's bytes, absent targets are unlinked. Targets
        first declared by later versions are left alone — the best
        version never claimed them, and deleting a file it never
        claimed could remove standing work. The snapshots and the
        outcome record are persisted now (trees/ +
        version_outcomes.json): they are written only for runs
        shipping judged, so a single-version run's directory is
        exactly as before.
        """
        outcomes = [version_outcomes[v] for v in sorted(version_outcomes)]
        best = _best_version_outcome(outcomes)
        assert best is not None  # the caller guarantees >= 2 outcomes
        shipped_version = int(best["version"])
        # The checks the final version lost to the shipped one,
        # from the same check-state machinery the judge's brief
        # facts use — aimed between the two versions: green in the
        # shipped version's records, red in the final's.
        history: dict[str, dict[int, bool]] = {}
        labels: dict[str, str] = {}
        details: dict[str, str] = {}
        for outcome in outcomes:
            v = int(outcome["version"])
            states = check_states(
                version_measurements_map.get(v, []),
                version_probe_results.get(v, []),
            )
            for key, state in states.items():
                history.setdefault(key, {})[v] = state["ok"]
                labels[key] = state["label"]
                if state["detail"]:
                    details[key] = state["detail"]
        lost: list[dict[str, Any]] = []
        if shipped_version != final_version:
            pair_history = {
                key: {
                    v: ok
                    for v, ok in states.items()
                    if v in (shipped_version, final_version)
                }
                for key, states in history.items()
            }
            lost = regressed_checks(pair_history, labels, details, final_version)
        restored = False
        snapshot = version_snapshots.get(shipped_version)
        root_value = (plan.metadata or {}).get("repo_root")
        if shipped_version != final_version and snapshot is not None and root_value:
            root = Path(str(root_value))
            for target in sorted(snapshot):
                content = snapshot[target]
                resolved = root / target
                try:
                    if content is None:
                        resolved.unlink(missing_ok=True)
                    else:
                        resolved.parent.mkdir(parents=True, exist_ok=True)
                        resolved.write_bytes(content)
                except OSError:
                    continue
            restored = True
        for v, entries in sorted(version_snapshots.items()):
            self._run_store.write_version_tree(run_id, v, entries)
        shipping: dict[str, Any] = {
            "shipped_version": shipped_version,
            "final_version": final_version,
            "restored": restored,
            "versions": outcomes,
            "lost_checks": lost,
        }
        self._run_store.write_version_outcomes(run_id, outcomes, shipping)
        self._log(
            "loop.shipping.decision",
            run_id=run_id,
            plan_id=plan.plan_id,
            shipped_version=shipped_version,
            final_version=final_version,
            restored=restored,
            lost_checks=[fact["check"] for fact in lost],
        )
        if lineage_recorder is not None:
            # Campaign build #29: the settlement for the lineage
            # record — the shipped version, the restore, the lost
            # checks, and every candidate's rank facts, so the
            # record shows why the winner won.
            lineage_recorder.shipping_settled(shipping, outcomes)
        return shipping

    def _run_contract_probes(
        self, run_id: str, plan: ExecutionPlan, version: int
    ) -> list[dict[str, Any]]:
        """Run the plan's contract probes; stamp + return failures.

        Campaign build #3: the frozen clause list rides the plan
        metadata (system-stamped at planning); a plan without one
        has no probes and this is a no-op, exactly as before. The
        results replace the metadata's previous record — the brief
        and the verdict gate judge the CURRENT tree, while the
        audit log keeps every version's outcome.
        """
        clauses = clauses_from_metadata(plan.metadata)
        if not clauses:
            return []
        root_value = (plan.metadata or {}).get("repo_root")
        if not root_value:
            return []
        results = run_contract_probes(clauses, str(root_value))
        plan.metadata[PROBE_RESULTS_METADATA_KEY] = results
        self._store.save(plan)
        failures = probe_failures(results)
        self._log(
            "loop.contract_probes",
            run_id=run_id,
            plan_id=plan.plan_id,
            version=version,
            probes=len(results),
            failing=sorted({str(record["clause_id"]) for record in failures}),
        )
        return failures

    def _evaluate_goal(
        self,
        contract: GoalContract,
        plan: ExecutionPlan,
        measurements: list[dict[str, Any]],
        elapsed_s: float,
        escalation: str | None,
        *,
        prior_verified_clause_ids: set[str] | None = None,
        prior_clause_evidence: dict[str, dict[str, Any]] | None = None,
        unresolved_behavioural_timeouts: list[str] | None = None,
        shipped_clause_states: dict[str, dict[str, Any]] | None = None,
        shipped_version: int | None = None,
    ) -> tuple[str, str]:
        """Evaluate the goal: base measures, then the clause gate.

        The base evaluation (measures, plan state, escalation) is
        unchanged from before campaign build #3. When the plan
        carries a frozen contract-clause list, the clause
        adjustment then applies: a PASS requires every clause
        verified or explicitly waived — the loop does not grade
        its own homework — and the budget-ended and partial
        outcomes get their own verdict words (PARTIAL /
        INCONCLUSIVE) instead of being conflated into FAIL.
        Plans without clauses return the base verdict untouched.
        """
        verdict, detail, kind = self._evaluate_goal_base(
            contract, plan, measurements, elapsed_s, escalation
        )
        # BACKLOG #96 (fix B, minimal form): a behavioural
        # verification node timed out in some version and no
        # behavioural node completed successfully in that version
        # or later -- the behaviour was never checked, so a PASS
        # is not available no matter what presence checks say.
        # (Verdict layer 2026-12-27: INCONCLUSIVE now maps to its
        # own terminal status, never FAILED.)
        if verdict == VERDICT_PASS and unresolved_behavioural_timeouts:
            return (
                VERDICT_INCONCLUSIVE,
                detail
                + " — behavioural verification timed out and was "
                "never successfully re-run (nodes: "
                + ", ".join(unresolved_behavioural_timeouts)
                + "); the run cannot complete on presence checks alone",
            )
        _prior_verified = prior_verified_clause_ids or set()
        clauses = clauses_from_metadata(plan.metadata)
        if not clauses:
            return verdict, detail
        # BACKLOG #113 Fix C: when the clause gate decides the
        # verdict, the base PASS headline "no success measures
        # declared" mislabels the driver — measures are
        # structurally empty for bash/scaffold plans (#112).
        # Suppress the phrase; the clause accounting below names
        # the real driver. No measures are synthesized.
        if detail == "plan completed; no success measures declared":
            detail = "plan completed"
        waivers_raw = (plan.metadata or {}).get(WAIVERS_METADATA_KEY)
        waivers = waivers_raw if isinstance(waivers_raw, dict) else None
        probe_results = (plan.metadata or {}).get(PROBE_RESULTS_METADATA_KEY)
        states = clause_states(
            clauses,
            plan.nodes,
            probe_results if isinstance(probe_results, list) else [],
            waivers,
        )
        # BACKLOG #90: a clause an earlier version of this same run
        # verified (or that was waived) and that the final version's
        # evidence does not mark failed stays verified -- the delta
        # plan that replaced the node list did not un-verify work
        # the run already checked. Promotion is from "unverified"
        # only: a clause the final probes or final verification
        # nodes fail stays failed.
        #
        # BACKLOG #161 (F-B): promotion restores a clause only when
        # the final version's evidence about it is silence. When
        # the final version DID run one of the clause's in-scope
        # verification nodes and it failed, the final evidence is a
        # failure the #147 shared-node granularity softened to
        # "unverified" (a shared verifier's single exit code cannot
        # be attributed to one clause) -- restoring the clause from
        # an earlier version labelled 9 of verification #5's runs
        # COMPLETED over a final verifier that was still failing,
        # the sample's strict-mislabel mechanism. Such a clause
        # stays unverified. A clause whose verifier the final
        # version dropped, or whose only failed verifier is an
        # out-of-scope full-suite node (never listed in
        # verify_nodes), still promotes exactly as before.
        _final_node_status = {node.id: node.status for node in plan.nodes}
        for _cid in _prior_verified:
            _info = states.get(_cid)
            if _info is not None and _info["state"] == "unverified":
                _ran_failed = [
                    _nid
                    for _nid in (_info.get("verify_nodes") or [])
                    if _final_node_status.get(_nid) == PlanStatus.FAILED
                ]
                if _ran_failed:
                    _info["reasons"] = list(_info.get("reasons") or []) + [
                        "not restored from an earlier version: "
                        "final-version verification node(s) "
                        + ", ".join(_ran_failed)
                        + " ran and failed"
                    ]
                    continue
                _info["state"] = "verified"
                _info["reasons"] = list(_info.get("reasons") or []) + [
                    "verified by an earlier plan version of this run"
                ]
        # BACKLOG #172 (slice 2): cross-version evidence
        # composition with a staleness guard. A clause the final
        # version leaves unverified -- but whose final probes are
        # green -- composes to verified when an executing verifier
        # passed for it in some version AT-OR-AFTER the last version
        # that wrote the clause's files (a write after the verifier
        # pass makes that pass stale; do not compose across it).
        # A final-version in-scope verifier that ran and failed
        # blocks composition exactly as it blocks #90 promotion
        # (#161 F-B). The reason names both evidence versions.
        _evidence = prior_clause_evidence or {}
        if _evidence:
            _probe_list = (
                probe_results if isinstance(probe_results, list) else []
            )
            _final_probe_green: dict[str, bool] = {}
            for _rec in _probe_list:
                if isinstance(_rec, dict):
                    _cid2 = str(_rec.get("clause_id"))
                    _final_probe_green[_cid2] = (
                        _final_probe_green.get(_cid2, True)
                        and bool(_rec.get("ok"))
                    )
            for _cid, _ev in _evidence.items():
                _info = states.get(_cid)
                if _info is None or _info["state"] != "unverified":
                    continue
                if not _final_probe_green.get(_cid):
                    continue
                _vv = _ev.get("verifier_version")
                if not isinstance(_vv, int):
                    continue
                _lw = _ev.get("last_write_version")
                if isinstance(_lw, int) and _vv < _lw:
                    _info["reasons"] = list(_info.get("reasons") or []) + [
                        "cross-version evidence not composed: "
                        f"executing verifier {_ev.get('verifier_node')} "
                        f"passed in version {_vv}, before the last "
                        f"write to the clause in version {_lw} "
                        "(stale, BACKLOG #172)"
                    ]
                    continue
                _ran_failed = [
                    _nid
                    for _nid in (_info.get("verify_nodes") or [])
                    if _final_node_status.get(_nid) == PlanStatus.FAILED
                ]
                if _ran_failed:
                    _info["reasons"] = list(_info.get("reasons") or []) + [
                        "cross-version evidence not composed: "
                        "final-version verification node(s) "
                        + ", ".join(_ran_failed)
                        + " ran and failed (BACKLOG #161 F-B)"
                    ]
                    continue
                _info["state"] = "verified"
                _info["reasons"] = list(_info.get("reasons") or []) + [
                    "composed cross-version evidence (BACKLOG #172): "
                    f"executing verifier {_ev.get('verifier_node')} "
                    f"passed in version {_vv} (at-or-after last write "
                    f"version {_lw}); probes green in the final version"
                ]
        # BACKLOG #167 step 4 (blocked-branch design §5): a live
        # stand-in caps the verdict. A clause the final plan serves
        # ONLY through an active substitution whose record does not
        # allow production counts as unverified, not verified — the
        # verification on record is the stand-in's own work. The
        # demotion runs after the #90 promotion above, on the final
        # plan's own service, so it is the last word on what the
        # shipped plan itself proves; the ordinary accounting below
        # then caps the run at PARTIAL for that clause.
        sub_records = active_substitution_records(plan.metadata)
        if sub_records:
            for _cid, _info in states.items():
                if _info["state"] != "verified":
                    continue
                _record = clause_substitution_cap(
                    _cid, plan.nodes, sub_records
                )
                if _record is not None:
                    _info["state"] = "unverified"
                    _limits = (
                        "; ".join(
                            str(item)
                            for item in _record.get("functional_limits")
                            or []
                        )
                        or "none declared"
                    )
                    _info["reasons"] = list(_info.get("reasons") or []) + [
                        "served only by active substitution "
                        f"{_record.get('id')} (stand-in node "
                        f"'{_record.get('node_id')}' for blocked node "
                        f"'{_record.get('blocked_node_id')}', "
                        "production_allowed: false); functional "
                        f"limits: {_limits}"
                    ]
        verified = sorted(
            cid for cid, info in states.items() if info["state"] == "verified"
        )
        waived = sorted(
            cid for cid, info in states.items() if info["state"] == "waived"
        )
        failed = sorted(
            cid for cid, info in states.items() if info["state"] == "failed"
        )
        unverified = sorted(
            cid for cid, info in states.items() if info["state"] == "unverified"
        )
        accounting = (
            f"contract clauses: {len(verified) + len(waived)}/{len(clauses)} "
            "verified or waived"
        )
        if failed:
            accounting += f"; failed: {', '.join(failed)}"
        if unverified:
            accounting += f"; unverified: {', '.join(unverified)}"
        detail = f"{detail} [{accounting}]"
        if verdict == VERDICT_PASS:
            if not failed and not unverified:
                return VERDICT_PASS, detail
            if failed and not verified and not waived:
                return VERDICT_FAIL, detail
            return VERDICT_PARTIAL, detail
        if verdict == VERDICT_FAIL and kind in ("escalation", "plan_failed"):
            if not failed and not unverified:
                # BACKLOG #161 (F-C): the conversion's premise --
                # "every contract clause verified or waived" -- is
                # judged on the final plan plus cross-version
                # promotion. When the run shipped an earlier
                # version's restored tree, the premise must ALSO
                # hold for the shipped version's own accounting:
                # verification #5 run 19 shipped v1 restored (its
                # server verifier had timed out and never passed)
                # on clause evidence earned by later versions, and
                # was labelled COMPLETED at 6/22. A restored tree
                # whose own accounting does not support the premise
                # ends the run inconclusive/partial, not PASS.
                _ship_gap = _shipped_override_gap(
                    states, shipped_clause_states, shipped_version
                )
                if _ship_gap is not None:
                    if kind == "escalation":
                        return VERDICT_INCONCLUSIVE, detail + _ship_gap
                    return VERDICT_PARTIAL, detail + _ship_gap
                # BACKLOG #90: every clause stands verified or
                # waived and the final probes do not fail any of
                # them -- the run's checks are green, so a terminal
                # escalation (a spent re-plan budget, a re-planner
                # failure after the work was verified) does not
                # override the completed verification. The label
                # follows the checks.
                return (
                    VERDICT_PASS,
                    detail
                    + " -- every contract clause verified or waived; "
                    "the terminal escalation does not override the "
                    "completed verification",
                )
            if not failed and unverified:
                # Verdict layer (2026-12-27): a process ending —
                # escalation, repair stall, blocked ledger,
                # auxiliary timeout — with NO clause failed is
                # inconclusive, whatever the verified count. The
                # old ladder returned PARTIAL (hence FAILED)
                # when some clauses verified and the rest were
                # merely unverified, and FAIL when none had
                # verified yet: execution history held veto
                # power over the tree. FAIL/PARTIAL now require
                # failed-clause evidence; unverified caps the
                # run at INCONCLUSIVE and blocks PASS exactly
                # as before.
                return (
                    VERDICT_INCONCLUSIVE,
                    detail
                    + " — the run ended before verification completed; "
                    "no clause failed",
                )
            if (verified or waived) and failed:
                return VERDICT_PARTIAL, detail
        return verdict, detail

    def _evaluate_goal_base(
        self,
        contract: GoalContract,
        plan: ExecutionPlan,
        measurements: list[dict[str, Any]],
        elapsed_s: float,
        escalation: str | None,
    ) -> tuple[str, str, str]:
        """The pre-build-#3 goal evaluation, plus a failure kind.

        The kind names which channel produced a FAIL (wall clock,
        escalation, plan state, or the contract's own measures) so
        the clause adjustment can tell a budget-ended run from a
        verified-unmet one without sniffing the detail text. The
        base rule stands as before: a run that passes every node
        but misses the contract's success measures is a goal
        failure — and evidence the criteria need strengthening, by
        a human, between runs.
        """
        if elapsed_s > contract.budget.max_wall_clock_s:
            return VERDICT_FAIL, (
                f"wall-clock budget exceeded: {elapsed_s:.1f}s > "
                f"{contract.budget.max_wall_clock_s}s"
            ), "wall_clock"
        if escalation is not None:
            return VERDICT_FAIL, f"escalated: {escalation}", "escalation"
        if plan.status == PlanStatus.FAILED:
            failed = [n.id for n in plan.nodes if n.status == PlanStatus.FAILED]
            return VERDICT_FAIL, f"plan failed; failed nodes: {failed}", "plan_failed"
        if plan.status == PlanStatus.NEEDS_TOOL:
            return VERDICT_FAIL, "plan needs a tool that does not exist yet", "needs_tool"
        if plan.status == PlanStatus.INCONCLUSIVE:
            return (
                VERDICT_INCONCLUSIVE,
                "plan ended inconclusive; no deterministic evidence either way",
                "plan_failed",
            )
        if plan.status == PlanStatus.AWAITING_APPROVAL:
            return VERDICT_UNMEASURABLE, "plan paused awaiting approval", "awaiting"
        if not contract.success_measures:
            return VERDICT_PASS, "plan completed; no success measures declared", "pass"

        merged: dict[str, Any] = {}
        for measurement in measurements:
            merged.update(measurement.get("metrics") or {})
        for measure in contract.success_measures:
            if measure.metric not in merged:
                return VERDICT_UNMEASURABLE, (
                    f"success measure {measure.name!r} unmeasurable: "
                    f"metric {measure.metric!r} not reported"
                ), "measure_missing"
            value = merged[measure.metric]
            if not isinstance(value, (int, float)) or isinstance(value, bool):
                return VERDICT_FAIL, (
                    f"success measure {measure.name!r}: metric "
                    f"{measure.metric!r} is not numeric: {value!r}"
                ), "measure_unmet"
            if not _compare(measure.op, float(value), float(measure.value)):
                return VERDICT_FAIL, (
                    f"success measure {measure.name!r}: {measure.metric} "
                    f"{value} {measure.op} {measure.value} is false"
                ), "measure_unmet"
        return VERDICT_PASS, "all success measures met", "pass"

    def _resolve_verdict_seam(
        self,
        run_id: str,
        plan: ExecutionPlan,
        goal_verdict: str,
        goal_detail: str,
        escalation: str | None,
        decision_history: list[dict[str, Any]],
    ) -> tuple[str, str]:
        """QUEUE W W1: reach verdict_seam_resolution at finish.

        Called only on a process-terminal INCONCLUSIVE verdict.
        The seam's default verification pass is the terminal
        scoped contract probes over the shipped tree
        (contract_clauses.run_contract_probes over
        plan.metadata["repo_root"], with the plan's frozen
        clauses) -- no model call. A verified PASS/FAIL/PARTIAL
        from the seam becomes the run's criteria verdict; a
        no-verdict-yet outcome, a missing tree/clauses, or any
        seam error leaves the standing verdict untouched (the
        seam never breaks a finish).
        """
        try:
            clauses = clauses_from_metadata(plan.metadata)
            root_value = (plan.metadata or {}).get("repo_root")
            if not clauses or not root_value:
                return goal_verdict, goal_detail
            from freetalon.screening.failure_visibility import (
                failure_record_fragment,
                verdict_seam_resolution,
            )

            classification = failure_record_fragment(
                plan.status,
                goal_verdict=goal_verdict,
                goal_detail=goal_detail,
                escalation=escalation,
                decision_history=decision_history,
            ).get("failure_classification")
            resolution = verdict_seam_resolution(
                None,
                criteria_verdict=goal_verdict,
                failure_classification=classification,
                plan_status=plan.status,
                shipped_tree_root=root_value,
                clauses=clauses,
            )
        except Exception as exc:  # noqa: BLE001 - reported, not raised
            self._log(
                "loop.verdict_seam.error",
                run_id=run_id,
                plan_id=plan.plan_id,
                error=f"{type(exc).__name__}: {exc}",
            )
            return goal_verdict, goal_detail
        self._log(
            "loop.verdict_seam.resolution",
            run_id=run_id,
            plan_id=plan.plan_id,
            verification_invoked=resolution.get("verification_invoked"),
            verdict_state=resolution.get("verdict_state"),
            criteria_verdict=resolution.get("criteria_verdict"),
            failure_classification=resolution.get(
                "failure_classification"
            ),
        )
        if not resolution.get("verification_invoked"):
            return goal_verdict, goal_detail
        verified = resolution.get("criteria_verdict")
        reasons = "; ".join(
            str(r) for r in (resolution.get("verification_reasons") or [])
        )
        if verified == VERDICT_PASS:
            return (
                VERDICT_PASS,
                f"{goal_detail} — verdict seam: process-terminal "
                f"ending resolved by the verification pass over "
                f"the shipped tree ({reasons})",
            )
        if verified == VERDICT_FAIL:
            return (
                VERDICT_FAIL,
                f"{goal_detail} — verdict seam: verification pass "
                f"over the shipped tree failed ({reasons})",
            )
        if verified == VERDICT_PARTIAL:
            return (
                VERDICT_PARTIAL,
                f"{goal_detail} — verdict seam: verification pass "
                f"over the shipped tree was partial ({reasons})",
            )
        return (
            goal_verdict,
            f"{goal_detail} — verdict seam: verification pass over "
            f"the shipped tree produced no verdict yet ({reasons})",
        )
