"""Replan brief assembly and failure-anchoring methods for Judge."""

from __future__ import annotations

from typing import Any

from ..contract_clauses import (
    PROBE_RESULTS_METADATA_KEY,
    WAIVERS_METADATA_KEY,
    clause_system_facts,
    clauses_from_metadata,
    node_clause_declaration,
    uncovered_clauses,
)
from ..memory import write_targets_for_node, write_targets_for_nodes
from ..models import ExecutionPlan, GoalContract, PlanNode, PlanStatus
from .brief_bounds import _bound_failed_entries, _bound_memory
from .diagnostics import (
    _FAILING_TESTS_CAP,
    _diagnostic_fingerprint,
    _failing_test_definition_hashes,
    _failing_test_ids,
    _failure_diagnostics,
    _is_test_path_j,
    _is_timeout,
    check_states,
    implementation_traceback,
    regressed_checks,
)


class _ReplanBriefMixin:
    """Replan brief construction and check/clause/anchoring field builders."""

    def build_replan_brief(
        self,
        contract: GoalContract,
        plan: ExecutionPlan,
        measurements: list[dict[str, Any]],
        memory: list[dict[str, Any]],
        plan_version: int,
        failed_node_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        """Structured brief for the planner: same goal, new information.

        BACKLOG #167 (per-branch decide): with ``failed_node_ids``
        given, the brief is scoped to those failed nodes — one
        branch's failures, the brief that branch's re-plan decision
        produced. The plan-wide context (clauses, check history,
        regression facts) is unchanged; only the failed-node entries
        and the anchoring built from them narrow. Without it, the
        brief covers every FAILED node in the plan, exactly as
        before."""
        failed = [
            n
            for n in plan.nodes
            if n.status == PlanStatus.FAILED
            and (failed_node_ids is None or n.id in failed_node_ids)
        ]
        failed_entries: list[dict[str, Any]] = []
        new_fingerprints: dict[str, int] = {}
        for n in failed:
            diagnostics = _failure_diagnostics(n)
            entry: dict[str, Any] = {
                "id": n.id,
                "objective": n.objective,
                "hypothesis": n.hypothesis,
                "assigned_claw": n.assigned_claw,
                # The node's inputs ride along so repeat detection
                # (validate_delta_plan) can compute the failed
                # approach's substance signature from what the
                # node actually did, not from its wording. The
                # planner's brief prompt reads only the prose
                # fields and the bounded diagnostics below; the raw
                # inputs are for the judge.
                "inputs": dict(n.inputs or {}),
                "measurement": n.measurement,
                "error": n.error,
                # The failure's substance, from the node's own
                # captured output: the criterion detail alone
                # ("exit_code 1 != 0") tells the planner THAT the
                # node failed, never WHAT failed. Empty when the
                # node captured no output.
                "diagnostics": diagnostics,
                # BACKLOG #147: the implementation-file traceback
                # frames + first exception line from the node's
                # full captured output, so the re-plan brief names
                # the implementation defect, not just the unittest
                # tail. Empty when no impl frame exists.
                "implementation_traceback": implementation_traceback(
                    n,
                    worktree_root=(plan.metadata or {}).get("repo_root"),
                    produced_files=write_targets_for_nodes(plan.nodes),
                ),
            }
            fingerprint = _diagnostic_fingerprint(diagnostics)
            if fingerprint is not None:
                first_version = self._briefed_diagnostics.get(fingerprint)
                if first_version is not None and first_version < plan_version:
                    entry["repeated_diagnostic"] = fingerprint
                    entry["repeated_from_version"] = first_version
                new_fingerprints.setdefault(fingerprint, plan_version)
            failed_entries.append(entry)
        self._briefed_diagnostics.update(new_fingerprints)
        # Re-plan brief payload bound (run 69 / run 26 overflow):
        # cap the two payloads that can make the next re-plan
        # un-callable, at this construction seam. No-ops at or
        # under the caps, so an ordinary brief is byte-identical.
        failed_entries, failed_bound = _bound_failed_entries(failed_entries)
        memory, memory_bound = _bound_memory(memory)
        brief = {
            "goal": contract.model_dump(mode="json"),
            "plan_id": plan.plan_id,
            "plan_version": plan_version,
            "failed_nodes": failed_entries,
            "measurements": measurements,
            "memory": memory,
            "remaining_budget": self.remaining_budget(),
            "instruction": (
                "Produce a delta plan. Do not repeat a recorded failed "
                "approach: repeats are detected structurally, by "
                "capability and targets, never by wording — if you "
                "revisit a failed node's ground, change the mechanism "
                "or the targets. Shrink scope before growing it."
            ),
        }
        if failed_bound is not None:
            brief["failed_nodes_bound"] = failed_bound
        if memory_bound is not None:
            brief["memory_bound"] = memory_bound
        brief.update(self._anchoring_fields(plan, plan_version, failed))
        brief.update(self._clause_fields(plan))
        brief.update(self._timeout_repair_target_fields(plan, brief))
        self._record_check_states(plan, plan_version, measurements)
        brief.update(self._regression_fields(plan_version))
        return brief

    def _record_check_states(
        self,
        plan: ExecutionPlan,
        plan_version: int,
        measurements: list[dict[str, Any]],
    ) -> None:
        """Fold one version's check states into the history.

        Sources: the version's measurements (the brief's own
        argument) and the contract probe results the loop stamped
        into the plan metadata after the version executed — the
        same records _clause_fields reads. Nothing here is model
        output; see check_states.
        """
        probe_results = (plan.metadata or {}).get(PROBE_RESULTS_METADATA_KEY)
        states = check_states(
            measurements,
            probe_results if isinstance(probe_results, list) else [],
        )
        for key, state in states.items():
            self._check_history.setdefault(key, {})[plan_version] = state["ok"]
            self._check_labels[key] = state["label"]
            if state["detail"]:
                self._check_details[key] = state["detail"]

    def _regression_fields(self, plan_version: int) -> dict[str, Any]:
        """The brief's regression facts (campaign build #18).

        Checks that were green in an earlier version of this run
        and are red in the version being briefed — ground an
        earlier version had and the current tree lost (arm #27:
        a v2 seam edit made the wrong-method probe flows green;
        v4's rewrite dropped the handler, the shipped tree
        answered 501, and no brief ever said so). Computed from
        the recorded check history, never from model output.
        Present only when non-empty, so a brief with no
        regressions is exactly the brief of before.
        """
        facts = regressed_checks(
            self._check_history,
            self._check_labels,
            self._check_details,
            plan_version,
        )
        return {"regression_facts": facts} if facts else {}

    def _timeout_repair_target_fields(
        self, plan: ExecutionPlan, brief: dict[str, Any]
    ) -> dict[str, Any]:
        """The brief's F7 repair targets (BACKLOG #160).

        Stamped only for the timeout shape: the brief names no
        failing tests (nothing attributes the failure to any test)
        and at least one failed node timed out. The targets are
        the non-test files written by the nodes that implement
        the brief's uncovered clauses — the implementation files
        the re-plan should repair, named by the system so the
        planner's prompt can steer at them (see the target-
        steering block in planner._format_brief_for_prompt).
        A test-suspect determination cannot arise in this shape:
        the suspect evidence is traceback frames in test files,
        and a timeout's captured output carries none — the run-1
        dots shape is exactly why the brief is blind. Any other
        brief shape returns {} and the brief is unchanged.
        """
        if brief.get("failing_tests"):
            return {}
        failed = [n for n in plan.nodes if n.status == PlanStatus.FAILED]
        if not any(_is_timeout(n) for n in failed):
            return {}
        uncovered_ids = {
            str(entry.get("id"))
            for entry in brief.get("uncovered_clauses") or []
            if isinstance(entry, dict) and entry.get("id")
        }
        if not uncovered_ids:
            return {}
        targets: set[str] = set()
        for node in plan.nodes:
            implements, _verifies, error = node_clause_declaration(node)
            if error is not None or not (set(implements) & uncovered_ids):
                continue
            for target in write_targets_for_node(node):
                if not _is_test_path_j(target):
                    targets.add(target)
        if not targets:
            return {}
        return {"implementation_repair_targets": sorted(targets)}

    def _clause_fields(self, plan: ExecutionPlan) -> dict[str, Any]:
        """The brief's contract-clause record (campaign build #3).

        Computed from the plan's frozen clause list (plan metadata,
        system-stamped at planning), the current plan's coverage
        declarations and node outcomes, and the loop's latest probe
        results — never from model output. Because the brief is
        rebuilt from current state at every version, a clause stays
        listed until it verifies: the re-plan always sees the full
        open obligation set next to the failing tests, including
        obligations no test has ever exercised (the arm-#10/#11
        blindness, where defects outside the loop's own failing
        tests were never targeted). Empty for plans whose goal
        named no contract.
        """
        clauses = clauses_from_metadata(plan.metadata)
        if not clauses:
            return {}
        probe_results = (plan.metadata or {}).get(PROBE_RESULTS_METADATA_KEY)
        probe_list = probe_results if isinstance(probe_results, list) else []
        waivers_raw = (plan.metadata or {}).get(WAIVERS_METADATA_KEY)
        # BACKLOG #143 Bundle 2 (diagnosis #142, item C): the
        # re-plan split's system-side classification input,
        # computed here from this plan version's own clause
        # declarations and node outcomes — the planner must not
        # have to trust brief-entry fields or reasons spellings
        # to tell a collateral verify-only clause from a clause
        # that genuinely needs implementing. Carry-forward
        # (clearance-v2 diagnosis, 2026-12-20): a verify-only
        # version inherits implement facts from the most recent
        # version that had them (see clause_system_facts).
        facts = clause_system_facts(
            clauses,
            plan.nodes,
            probe_list,
            previous_facts=self._clause_implement_history or None,
        )
        for clause_id, fact in facts.items():
            if fact.get("implement_nodes"):
                self._clause_implement_history[clause_id] = {
                    "implement_nodes": list(fact["implement_nodes"]),
                    "implement_passed": bool(fact.get("implement_passed")),
                }
        return {
            "uncovered_clauses": uncovered_clauses(
                clauses,
                plan.nodes,
                probe_list,
                waivers_raw if isinstance(waivers_raw, dict) else None,
            ),
            "clause_system_facts": facts,
        }

    def _anchoring_fields(
        self,
        plan: ExecutionPlan,
        plan_version: int,
        failed: list[PlanNode],
    ) -> dict[str, Any]:
        """The brief's anchoring record: failing tests + write history.

        Computed from the executed plan and this judge's own brief
        history, never from model output. "failing_tests" names the
        tests the failed nodes' captured output reports.
        "stagnation" is present only when that set is identical to
        the previous brief's — the signal exam re-arm #8 lacked while
        three re-plans rewrote the same file against the same three
        failures. The file lists name what the run has produced:
        targets the most recent version did not revise, and targets
        declared by some version but missing on disk.
        """
        failing: set[str] = set()
        for node in failed:
            failing |= _failing_test_ids(node)
        failing_tests = sorted(failing)[:_FAILING_TESTS_CAP]
        # BACKLOG #151 Fix C: this version's failing-test
        # definition hashes, computed from the tree the brief
        # answers -- the stagnation record below carries them
        # next to the previous brief's, so the gate can tell a
        # changed definition (a new approach) from a repeated one
        # at definition granularity, not file granularity.
        current_definitions = _failing_test_definition_hashes(
            plan, failing_tests
        )
        current_targets = write_targets_for_nodes(plan.nodes)
        for target in current_targets:
            self._file_last_written[target] = plan_version
            self._declared_targets.add(target)
        never_revised = sorted(
            target
            for target, version in self._file_last_written.items()
            if version < plan_version
        )
        missing = self._missing_declared_targets(plan)
        missing_set = set(missing)
        fields: dict[str, Any] = {
            "failing_tests": failing_tests,
            "produced_files": sorted(
                target
                for target in self._declared_targets
                if target not in missing_set
            ),
            "never_revised_files": never_revised,
            "missing_declared_files": missing,
        }
        current_set = frozenset(failing_tests)
        if current_set and current_set == self._previous_failing_tests:
            previous_definitions = {
                test_id: self._previous_failing_definitions[test_id]
                for test_id in failing_tests
                if test_id in self._previous_failing_definitions
            }
            pairs = [
                (
                    self._previous_failing_definitions.get(test_id),
                    current_definitions.get(test_id),
                )
                for test_id in failing_tests
            ]
            definitions_identical: bool | None = None
            if pairs and all(before and after for before, after in pairs):
                definitions_identical = all(
                    before == after for before, after in pairs
                )
            elif any(
                before and after and before != after
                for before, after in pairs
            ):
                definitions_identical = False
            fields["stagnation"] = {
                "failing_tests": failing_tests,
                "unchanged_since_version": self._failing_tests_since,
                "last_change_files": current_targets,
                "failing_test_definitions": current_definitions,
                "previous_failing_test_definitions": previous_definitions,
                "definitions_identical": definitions_identical,
            }
            if self._repair_noops:
                fields["stagnation"]["repair_noop_versions"] = [
                    record["version"] for record in self._repair_noops
                ]
                fields["stagnation"]["materialized_diff_hash"] = (
                    self._repair_noops[-1]["materialized_diff_hash"]
                )
        elif current_set != self._previous_failing_tests:
            self._failing_tests_since = plan_version if current_set else None
        if self._repair_noops:
            # BACKLOG #164 (A-1): a repair that materialized no
            # change on its declared targets counts as a failed
            # attempt, with feedback the planner's brief renders
            # verbatim -- the fill was a no-op; produce different
            # content.
            latest_noop = self._repair_noops[-1]
            fields["repair_noop"] = {
                "version": latest_noop["version"],
                "targets": list(latest_noop["targets"]),
                "materialized_diff_hash": latest_noop[
                    "materialized_diff_hash"
                ],
                "count": len(self._repair_noops),
                "versions": [
                    record["version"] for record in self._repair_noops
                ],
            }
            fields["repair_noop_feedback"] = (
                "Repair no-op (system, BACKLOG #164): the re-plan "
                f"that produced plan version {latest_noop['version']} "
                "declared write target(s) "
                f"{', '.join(latest_noop['targets'])} but "
                "materialized NO change -- every target is "
                "byte-identical to the previous version "
                "(materialized diff hash "
                f"{latest_noop['materialized_diff_hash']}). That "
                f"version counts as a FAILED repair attempt "
                f"({len(self._repair_noops)} in this run). Do not "
                "resubmit the standing content: the next delta "
                "must produce different bytes for the repair "
                "target(s)."
            )
        self._previous_failing_tests = current_set
        self._previous_failing_definitions = current_definitions
        return fields
