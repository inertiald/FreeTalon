"""Run-state persistence, summary writing, and audit logging mixin."""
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

def _resume_bundle(state: dict[str, Any]) -> dict[str, Any]:
    """Rebuild the loop's live accumulators from a run_state dict.

    BACKLOG #167 step 3: the inverse of _persist_run_state's
    write — the branch records become the accumulator dict keyed
    by branch id (their members are already [version, node_id]
    pairs), the branch causes are re-derived from the records
    (a completed branch's cause was cleared at write time and
    stays cleared), the park first-seen stamps are rebuilt from
    the park records so a re-park keeps its original timestamp,
    and the version-keyed loop maps get their integer keys back.
    The judge's snapshot rides along for Judge.from_snapshot.
    """
    loop_state = state.get("loop") or {}

    def _int_keyed(mapping: Any) -> dict[int, Any]:
        return {
            int(key): value for key, value in (mapping or {}).items()
        }

    branch_records: dict[str, dict[str, Any]] = {}
    branch_causes: dict[str, dict[str, str]] = {}
    park_first_seen: dict[tuple[str, str, int], str] = {}
    for record in state.get("branches") or []:
        key = str(record.get("branch_id"))
        branch_records[key] = record
        if record.get("state") != "completed" and (
            record.get("cause") or record.get("detail")
        ):
            branch_causes[key] = {
                "cause": str(record.get("cause") or ""),
                "detail": str(record.get("detail") or ""),
            }
        for park in record.get("parks") or []:
            park_first_seen[
                (key, str(park.get("node_id")), int(park.get("plan_version") or 0))
            ] = str(park.get("parked_at") or "")
    return {
        "judge_snapshot": state.get("judge") or {},
        "version": int(state.get("version") or 1),
        "started_at": str(
            state.get("started_at") or datetime.now(UTC).isoformat()
        ),
        "attempts": [
            dict(entry) for entry in loop_state.get("attempts") or []
        ],
        "decision_history": [
            dict(entry) for entry in loop_state.get("decision_history") or []
        ],
        "version_outcomes": _int_keyed(loop_state.get("version_outcomes")),
        "version_probe_results": _int_keyed(
            loop_state.get("version_probe_results")
        ),
        "declared_targets_all": set(
            loop_state.get("declared_targets_all") or []
        ),
        "repair_candidate_versions": set(
            int(v) for v in loop_state.get("repair_candidate_versions") or []
        ),
        "branch_records": branch_records,
        "branch_causes": branch_causes,
        "park_first_seen": park_first_seen,
        # BACKLOG #167 (per-branch decide): which branch each plan
        # version was produced to answer (its provenance — the
        # attribution that survives delta redraws). Records written
        # before the map existed restore empty; their versions key
        # by responds_to / registry exactly as before.
        "version_branches": {
            int(version): str(key)
            for version, key in _int_keyed(
                loop_state.get("version_branches")
            ).items()
        },
    }

class _PersistenceMixin:
    def _persist_run_state(
        self,
        run_id: str,
        *,
        judge: Judge,
        plan: ExecutionPlan,
        version: int,
        attempts: list[dict[str, Any]],
        decision_history: list[dict[str, Any]],
        version_outcomes: dict[int, dict[str, Any]],
        version_probe_results: dict[int, list[dict[str, Any]]],
        declared_targets_all: set[str],
        repair_candidate_versions: set[int],
        branch_records: dict[str, dict[str, Any]],
        branch_causes: dict[str, dict[str, str]],
        park_first_seen: dict[tuple[str, str, int], str],
        started_at: str,
        finished: bool = False,
        decision: JudgeDecision | None = None,
        terminal_stamp: tuple[str, str] | None = None,
        branch_context: dict[str, Any] | None = None,
    ) -> None:
        """Rewrite run_state.json from the loop's live state.

        BACKLOG #167 step 2 (blocked-branch design §3): one persisted
        state file per run carrying the judge's counters, the loop's
        bookkeeping, and one record per branch with a structured
        cause for every parked or failed branch — sufficient for a
        later resume to reconcile from the file alone (step 3).
        Called at every decision point, at every park, and at
        finish; the write itself is atomic (RunStore.write_run_state),
        so the file is always complete up to the last call even if
        the process dies mid-run.

        Branch identity across versions: a node whose ``responds_to``
        names a node already recorded joins that node's branch;
        every other node groups under its own version's branch key.
        The accumulators (branch_records / branch_causes /
        park_first_seen) are mutated in place so the next call sees
        the full history.
        """
        registry = build_registry(plan)
        known: dict[str, str] = {}
        for acc_key, acc in branch_records.items():
            for _v, nid in acc["members"]:
                known.setdefault(nid, acc_key)

        # BACKLOG #167 (per-branch decide): the effective branch key.
        # A delta version is produced to answer exactly one branch's
        # re-plan brief, so the version's provenance (carried in
        # branch_context) names the branch of every node in it —
        # this is what holds attribution when a redrawn delta node
        # carries no responds_to and its shape (chain vs merge)
        # changes the registry key between versions. responds_to
        # still wins when it names a recorded branch and does not
        # contradict the provenance; with no provenance (version 1,
        # multi-branch plans, records written before the map
        # existed) keying is exactly the step-2 rule.
        provenance = (branch_context or {}).get("version_branch")

        def _key(node: PlanNode) -> str:
            if node.responds_to and node.responds_to in known:
                target = known[node.responds_to]
                if provenance is None or target == provenance:
                    return target
            if provenance is not None:
                return provenance
            return registry.branch_key(node.id)

        verdicts = branch_verdicts(plan, key_fn=_key)
        node_map = plan.node_map()
        failed_keys = {
            _key(node) for node in plan.nodes if node.status == PlanStatus.FAILED
        }
        if decision is not None:
            # The decision being recorded stamps the branches that
            # carry this plan's failures with its classified cause
            # (the judge's failure_class vocabulary). An unclassified
            # decision keeps the first reason a branch was stamped
            # with; a classified one replaces it.
            if decision.failure_class:
                for key in failed_keys:
                    branch_causes[key] = {
                        "cause": decision.failure_class,
                        "detail": decision.reason,
                    }
            else:
                for key in failed_keys:
                    branch_causes.setdefault(
                        key, {"cause": "", "detail": decision.reason}
                    )
        if terminal_stamp is not None:
            # A loop-originated terminal break (gate denial, re-plan
            # failure, delta rejection) names its own cause.
            cause, detail = terminal_stamp
            for key in failed_keys:
                branch_causes[key] = {"cause": cause, "detail": detail}
        if decision_history:
            # The entry recorded for this version carries the
            # decision's failure class and the branches that failed
            # under it, so a resumer reading only the history can
            # route each failure to its branch. Stamped once, at the
            # first persist that follows the append.
            entry = decision_history[-1]
            if "branch_ids" not in entry:
                if decision is not None:
                    entry["failure_class"] = decision.failure_class
                elif terminal_stamp is not None:
                    entry["failure_class"] = terminal_stamp[0]
                else:
                    entry["failure_class"] = ""
                entry["branch_ids"] = sorted(failed_keys)
                entry["branch_id"] = (
                    entry["branch_ids"][0]
                    if len(entry["branch_ids"]) == 1
                    else None
                )
        now_iso = datetime.now(UTC).isoformat()
        for key, vent in verdicts.items():
            acc = branch_records.setdefault(
                key,
                {
                    "branch_id": key,
                    "root_node_id": key.split("+")[0],
                    "root_node_ids": key.split("+"),
                    "members": [],
                    "state": vent["verdict"],
                    "cause": "",
                    "detail": "",
                    "replans_used": 0,
                    "nodes_by_status": {},
                    "parks": [],
                    "substitutions": [],
                },
            )
            seen = {(v, nid) for v, nid in acc["members"]}
            for nid in vent["nodes"]:
                if (version, nid) not in seen:
                    acc["members"].append([version, nid])
                    seen.add((version, nid))
            acc["state"] = vent["verdict"]
            acc["nodes_by_status"] = vent["by_status"]
            acc["replans_used"] = judge.replans_by_branch.get(key, 0)
            parks: list[dict[str, Any]] = []
            for nid in vent["nodes"]:
                node = node_map[nid]
                if node.status not in (
                    PlanStatus.PARKED,
                    PlanStatus.AWAITING_APPROVAL,
                ):
                    continue
                parked_at = park_first_seen.setdefault(
                    (key, nid, version), now_iso
                )
                action = str(
                    node.inputs.get("action") or node.assigned_claw or node.id
                )
                if node.status == PlanStatus.AWAITING_APPROVAL:
                    packet_id = self._gate_packets.get(run_id)
                    parks.append(
                        {
                            "node_id": nid,
                            "state": node.status.value,
                            "cause": "awaiting_approval",
                            "detail": node.park_reason
                            or "awaiting approval at the gate",
                            "needed_from": "operator",
                            "needed_what": (
                                "approval decision for gate packet "
                                f"{packet_id}"
                                if packet_id
                                else "an approval decision at the gate"
                            ),
                            "parked_at": parked_at,
                            "plan_version": version,
                            "resume_ref": packet_id,
                            "inputs_hash": compute_packet_hash(
                                action, node.id, dict(node.inputs)
                            ),
                        }
                    )
                else:
                    parks.append(
                        {
                            "node_id": nid,
                            "state": node.status.value,
                            "cause": "external_input",
                            "detail": node.park_reason
                            or "waiting on external input",
                            "needed_from": "operator",
                            "needed_what": node.park_reason
                            or "external input",
                            "parked_at": parked_at,
                            "plan_version": version,
                            "resume_ref": None,
                            "inputs_hash": compute_packet_hash(
                                action, node.id, dict(node.inputs)
                            ),
                        }
                    )
            acc["parks"] = parks
            if vent["verdict"] == "completed":
                # The branch's failure was answered; its cause is
                # history, and the members list already tells it.
                branch_causes.pop(key, None)
                acc["cause"] = ""
                acc["detail"] = ""
            elif parks and vent["verdict"] in ("parked", "awaiting_approval"):
                acc["cause"] = parks[0]["cause"]
                acc["detail"] = parks[0]["detail"]
            elif key in branch_causes:
                acc["cause"] = branch_causes[key]["cause"]
                acc["detail"] = branch_causes[key]["detail"]
            elif vent["verdict"] == "failed" and not acc["detail"]:
                for nid in vent["nodes"]:
                    node = node_map[nid]
                    if node.status in (
                        PlanStatus.FAILED,
                        PlanStatus.NEEDS_TOOL,
                    ) and node.error:
                        acc["detail"] = node.error
                        break
        # BACKLOG #167 step 4: an active substitution whose
        # blocked node has since been answered by an ordinary node
        # — no stand-in declaration of its own — that COMPLETED
        # with a non-FAIL measurement is marked replaced: the
        # original was restored and verified by the ordinary path,
        # so the verdict cap lifts with no special promotion step.
        # The refresh reads the live plan (the restoring node
        # stands COMPLETED in the version that ran it) and mutates
        # the metadata records in place, so the status rides the
        # metadata copy-forward into every later version. The
        # branch records then mirror the metadata list, grouped by
        # the branch each record answers.
        sub_records = substitutions_from_metadata(plan.metadata)
        if sub_records:
            for record in sub_records:
                if record.get("status", "active") != "active":
                    continue
                blocked_id = str(record.get("blocked_node_id") or "")
                for node in plan.nodes:
                    # The restoring node belongs to a LATER version
                    # than the stand-in's (each version renumbers
                    # its nodes, so an id comparison cannot tell
                    # the stand-in from its replacement), answers
                    # the same blocked node, and carries no
                    # substitution declaration of its own.
                    if (
                        version > int(record.get("plan_version") or 0)
                        and node.responds_to == blocked_id
                        and node_substitution_declaration(node) is None
                        and node.status == PlanStatus.COMPLETED
                        and (node.measurement or {}).get("verdict")
                        != "FAIL"
                    ):
                        record["status"] = "replaced"
                        break
            subs_by_branch: dict[str, list[dict[str, Any]]] = {}
            for record in sub_records:
                subs_by_branch.setdefault(
                    str(record.get("branch_id") or ""), []
                ).append(dict(record))
            for acc_key, acc in branch_records.items():
                acc["substitutions"] = subs_by_branch.get(acc_key, [])
        # BACKLOG #167 (per-branch decide): finish-time settlement.
        # A branch record still reading running/waiting when the run
        # finishes is a stranded remainder, not a live branch: if
        # the branch itself closed, its record reads failed with the
        # closure's cause (stamped into branch_causes when the loop
        # registered it); otherwise its remaining members never ran
        # because another branch closed — the record reads skipped
        # and says so. Nothing is left "running" in a finished run's
        # record. A gate pause (settle_branches False) settles
        # nothing: the resume needs the live states.
        if finished and (branch_context or {}).get("settle_branches", True):
            closed_map = (branch_context or {}).get("closed_branches") or {}
            for acc_key, acc in branch_records.items():
                if acc["state"] not in ("running", "waiting"):
                    continue
                if acc_key in closed_map:
                    acc["state"] = "failed"
                    if not acc["cause"]:
                        acc["cause"] = closed_map[acc_key].get(
                            "failure_class", ""
                        )
                    if not acc["detail"]:
                        acc["detail"] = closed_map[acc_key].get(
                            "escalation", ""
                        )
                else:
                    acc["state"] = "skipped"
                    if not acc["detail"]:
                        if len(closed_map) == 1:
                            only_key = next(iter(closed_map))
                            only = closed_map[only_key]
                            acc["detail"] = (
                                f"members never ran: stranded behind "
                                f"closed branch {only_key} "
                                f"({only.get('failure_class') or 'closed'}: "
                                f"{only.get('escalation', '')})"
                            )
                            if not acc["cause"]:
                                acc["cause"] = only.get("failure_class", "")
                        elif closed_map:
                            acc["detail"] = (
                                "members never ran: stranded behind "
                                "closed branches "
                                + ", ".join(sorted(closed_map))
                            )
                        else:
                            acc["detail"] = (
                                "the run ended before this branch's "
                                "remaining nodes could run"
                            )
        state = {
            "schema": 1,
            "run_id": run_id,
            "plan_id": plan.plan_id,
            "written_at": now_iso,
            "started_at": started_at,
            "finished": finished,
            "version": version,
            "judge": judge.snapshot_state(),
            "loop": {
                "version": version,
                "repair_candidate_versions": sorted(repair_candidate_versions),
                "attempts": attempts,
                "decision_history": decision_history,
                "version_outcomes": {
                    str(v): outcome
                    for v, outcome in sorted(version_outcomes.items())
                },
                "version_probe_results": {
                    str(v): records
                    for v, records in sorted(version_probe_results.items())
                },
                "declared_targets_all": sorted(declared_targets_all),
                # BACKLOG #167 (per-branch decide): the provenance
                # map and the still-queued branch re-plans, so a
                # resume keys later versions exactly as this run
                # did. Additive: older readers ignore both keys.
                "version_branches": {
                    str(v): key
                    for v, key in sorted(
                        (
                            (branch_context or {}).get("version_branches")
                            or {}
                        ).items()
                    )
                    if key
                },
                "pending_branch_replans": list(
                    (branch_context or {}).get("pending_branch_ids") or []
                ),
            },
            "branches": [branch_records[key] for key in sorted(branch_records)],
        }
        # Delta pass-2 build (2026-12-19) slice 2: serialize the
        # run's delta_recovery accounting into run_state when the
        # plan carries it -- stamped directly on accepted metadata,
        # or inside the planning_failure stamp on terminal paths.
        # Absent otherwise, so a run with no delta activity keeps
        # exactly its previous state shape.
        _delta_recovery = (plan.metadata or {}).get("delta_recovery")
        if not isinstance(_delta_recovery, dict):
            _pf = (plan.metadata or {}).get("planning_failure")
            _delta_recovery = (
                _pf.get("delta_recovery") if isinstance(_pf, dict) else None
            )
        if isinstance(_delta_recovery, dict):
            state["delta_recovery"] = _delta_recovery
        # Command-repair build (2026-12-19): the cumulative
        # suite_gate_completions counter (see the loop accumulators):
        # the branch context's accumulated value wins; a direct
        # caller's plan stamp (or planning_failure stamp) is the
        # fallback, mirroring delta_recovery above. Absent when no
        # firing was ever counted, so a run with no suite-gate
        # activity keeps exactly its previous state shape.
        _sgc_state = (branch_context or {}).get("suite_gate_completions")
        if not isinstance(_sgc_state, dict):
            _sgc_state = (plan.metadata or {}).get("suite_gate_completions")
        if not isinstance(_sgc_state, dict):
            _pf_sgc = (plan.metadata or {}).get("planning_failure")
            _sgc_state = (
                _pf_sgc.get("suite_gate_completions")
                if isinstance(_pf_sgc, dict)
                else None
            )
        if isinstance(_sgc_state, dict) and (
            _sgc_state.get("fired") or _sgc_state.get("not_fired")
        ):
            state["suite_gate_completions"] = {
                "fired": int(_sgc_state.get("fired") or 0),
                "not_fired": int(_sgc_state.get("not_fired") or 0),
            }
        # Observability rider (2026-12-23, blocked/oscillation
        # diagnosis): unittest_module_completions gets the same
        # run_state serialization suite_gate_completions has had
        # since 2026-12-19 -- before the rider a failed call's
        # completion counters were persisted nowhere (they rode
        # only the accepted plan's metadata), and a diagnosis had
        # to reconstruct consultation by offline simulation. The
        # plan stamp wins; the planning_failure stamp is the
        # fallback, mirroring delta_recovery above. Absent when
        # no consultation was ever counted.
        _umc_state = (plan.metadata or {}).get(
            "unittest_module_completions"
        )
        if not isinstance(_umc_state, dict):
            _pf_umc = (plan.metadata or {}).get("planning_failure")
            _umc_state = (
                _pf_umc.get("unittest_module_completions")
                if isinstance(_pf_umc, dict)
                else None
            )
        if isinstance(_umc_state, dict) and (
            _umc_state.get("fired") or _umc_state.get("not_fired")
        ):
            state["unittest_module_completions"] = {
                "fired": int(_umc_state.get("fired") or 0),
                "not_fired": int(_umc_state.get("not_fired") or 0),
            }
        self._run_store.write_run_state(run_id, state)

    def _write_summary(
        self,
        run_id: str,
        plan: ExecutionPlan,
        contract: GoalContract,
        measurements: list[dict[str, Any]],
        goal_verdict: str,
        goal_detail: str,
        started_at: str,
        elapsed_s: float,
        *,
        plan_versions: int,
        attempts: list[dict[str, Any]],
        decision_history: list[dict[str, Any]],
        escalation: str | None,
        shipping: dict[str, Any] | None = None,
        terminal_status: str | None = None,
        operator_message: str | None = None,
    ) -> Path:
        lines = [
            f"# Run {run_id}",
            "",
            f"- Started: {started_at}",
            f"- Elapsed: {elapsed_s:.1f}s",
            f"- Goal: {contract.objective}",
            f"- Risk class: {contract.risk_class.value}",
            f"- Plan: {plan.plan_id} (status {plan.status.value}, "
            f"{plan_versions} version(s))",
            f"- Goal verdict: **{goal_verdict}** — {goal_detail}",
            *([f"- Terminal status: **{terminal_status}**"] if terminal_status is not None else []),
            "",
            "## Attempts",
            "",
        ]
        for attempt in attempts:
            lines.append(
                f"- v{attempt['version']}: {attempt['status']} "
                f"(failed: {attempt['failed'] or 'none'}, "
                f"verdicts: {attempt['verdicts']})"
            )
        if shipping is not None:
            # Campaign build #18: the shipping record — which
            # version's tree the run shipped, every version's rank
            # facts, and (when the shipped version is not the
            # final one) the checks the final version lost.
            lines += ["", "## Shipped version", ""]
            lines.append(
                f"- Shipped: v{shipping['shipped_version']} "
                f"(final version: v{shipping['final_version']})"
            )
            for outcome in shipping.get("versions", []):
                lines.append(
                    f"- v{outcome['version']}: probes green "
                    f"{outcome['probe_green']}/{outcome['probe_total']}, "
                    f"failed nodes {outcome['failed_nodes']}, "
                    f"failed criteria {outcome['failed_criteria']}"
                )
            if shipping["shipped_version"] != shipping["final_version"]:
                if shipping.get("restored"):
                    lines.append(
                        "- The final version's tree was NOT shipped: "
                        f"v{shipping['shipped_version']}'s tree was "
                        "restored from its snapshot."
                    )
                for fact in shipping.get("lost_checks", []):
                    lines.append(
                        f"- Lost in the final version: {fact['label']} "
                        f"(green in v{fact['green_in_version']}, failing "
                        f"in v{fact['current_version']})"
                    )
        lines += ["", "## Judge decisions", ""]
        for entry in decision_history:
            lines.append(
                f"- v{entry['version']}: {entry['decision']} — {entry['reason']}"
            )
        if escalation:
            lines += ["", f"Escalation: {escalation}", ""]
        sub_records = substitutions_from_metadata(plan.metadata)
        if sub_records:
            # BACKLOG #167 step 4: the run's stand-ins on the
            # summary's own account — what each replaced, its
            # status, and (while active) the functional limits the
            # record declares. The operator message (step 5)
            # renders from the branch record; this is the same
            # facts in the run's summary.
            lines += ["", "## Substitutions", ""]
            for record in sub_records:
                lines.append(
                    f"- `{record.get('node_id')}` stands in for "
                    f"`{record.get('blocked_node_id')}` "
                    f"({record.get('status', 'active')}): "
                    f"{record.get('substitute')}"
                )
                if record.get("status", "active") == "active":
                    for limit in record.get("functional_limits") or []:
                        lines.append(f"  - limit: {limit}")
        if operator_message:
            # BACKLOG #167 step 5: the operator message,
            # rendered from the persisted branch record — the
            # same text operator_message.md carries and the
            # RunResult returns, embedded so the summary tells
            # the whole story in one file.
            lines += ["", "## Operator message", "", operator_message]
        lines += ["", "## Nodes (final version)", ""]
        by_id = {m.get("node_id"): m for m in measurements}
        for node in plan.nodes:
            measurement = by_id.get(node.id, node.measurement or {})
            verdict = measurement.get("verdict", "—")
            lines.append(
                f"- `{node.id}` {node.objective} — {node.status.value} "
                f"(verdict {verdict})"
            )
            for result in measurement.get("results", []):
                mark = "✓" if result.get("passed") else (
                    "?" if not result.get("measured") else "✗"
                )
                lines.append(f"  - {mark} {result.get('detail')}")
        lines += ["", "## Measurements", ""]
        for measurement in measurements:
            lines.append(
                f"- `{measurement.get('node_id')}` (v{measurement.get('plan_version', 1)}): "
                f"{measurement.get('verdict')} "
                f"(exit {measurement.get('exit_code')}, "
                f"{measurement.get('duration_s')}s)"
            )
        lines.append("")
        return self._run_store.write_summary(run_id, "\n".join(lines))

    def _log(self, event: str, **fields: Any) -> None:
        if self._audit_logger is not None:
            self._audit_logger.log(event, **fields)

    def _log_decline_records(
        self,
        records: list[dict[str, Any]],
        run_id: str,
        plan_id: str,
        version: int,
        seen: int,
    ) -> int:
        """Audit-log the decline records appended since ``seen``.

        Campaign build #2: one event per record, named for its
        seam (loop.replan.local_repair_declined /
        loop.replan.scoped_edit_repair_declined) and carrying the
        reason code + detail the seam recorded. Returns the new
        high-water mark, so each record is logged exactly once
        across the two seam attempts of one re-plan decision.
        """
        for record in records[seen:]:
            event = (
                "loop.replan.local_repair_declined"
                if record.get("seam") == "local_repair"
                else "loop.replan.scoped_edit_repair_declined"
            )
            self._log(
                event,
                run_id=run_id,
                plan_id=plan_id,
                version=version,
                reason=record.get("reason", ""),
                detail=record.get("detail", ""),
            )
        return len(records)
