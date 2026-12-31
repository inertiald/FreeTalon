"""Delta-plan validation, self-repair, and stagnation gate methods for Judge."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..contract_clauses import landed_clause_ids, node_clause_declaration
from ..memory import (
    approach_for,
    approach_signature,
    describe_signature,
    write_targets_for_node,
    write_targets_for_nodes,
)
from ..models import ExecutionPlan, PlanNode
from ..substitutions import substitution_declaration_error
from .command_repair import (
    command_repair_delta_nodes,
    command_repair_grounding_rejection,
)
from .delta_validation import (
    _delta_declared_implements_error,
    _delta_materialized_implements_error,
    _delta_suspect_binding_error,
    _delta_test_write_error,
    _delta_test_write_no_sibling_error,
)
from .diagnostics import _is_test_path_j, _test_file_from_test_id_j
from .repeat import assess_approach_repeat


class _DeltaGateMixin:
    """Delta-plan legality gate, declaration/command repair, and stagnation checks."""

    def note_repair_noop(
        self,
        *,
        version: int,
        targets: list[str],
        materialized_diff_hash: str,
    ) -> None:
        """BACKLOG #164 (A-1): record a repair candidate whose
        materialized diff was empty on every declared target.

        The loop detects the no-op (its version snapshots are the
        #163 materialized-diff machinery's tree view) and notes it
        here; the judge carries the accounting into every later
        brief of the run -- as structured facts (repair_noop) and
        as rendered feedback (repair_noop_feedback) -- and into
        the stagnation record, so the failed attempt is counted
        where the planner can see it instead of sitting inert in
        run facts: verification #7 run 21's #156-noted test repair
        re-filled byte-identical content in three consecutive
        re-plans (tree shas constant v1-v4) and no gate counted
        any of them.
        """
        self._repair_noops.append(
            {
                "version": int(version),
                "targets": sorted(str(target) for target in targets),
                "materialized_diff_hash": str(materialized_diff_hash),
            }
        )

    def declaration_self_repair(
        self,
        brief: dict[str, Any],
        new_nodes: list[PlanNode],
        clauses: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]] | None:
        """BACKLOG #164 (A-4): one system annotation attempt for a
        delta rejected over a missing "implements" declaration.

        Verification #7 run 23 died terminally on ONE missing
        declaration on a test-writing node -- the missing fact
        was mechanically derivable from facts the plan itself
        owned and the run still burned its whole budget
        oscillating around it. The derivation (the planner-side
        helper's twin): implements := the node's verified
        clauses that are at once frozen contract clauses,
        members of the brief's uncovered (open) set, and
        already implemented by a sibling node in the same delta
        -- run 23's shape exactly (the test node verified
        C05-windows, an open clause its store.py sibling
        implemented). When every node the #149/#152 limbs would
        flag has such a derivable declaration, the system
        annotates it onto the node and returns the annotation
        records; the caller re-validates and only a clean
        re-validation accepts. Returns None when no node is
        flagged or any flagged node's declaration is NOT
        derivable (any leg of the intersection missing -- the
        lone verify-labelled rewrite, the #149 shape, among
        them): the rejection then stands exactly as today. The
        annotation is the system's, recorded by the caller in
        the accepted version's metadata -- never a silent
        rewrite of the model's plan.
        """
        failing_files = {
            derived
            for derived in (
                _test_file_from_test_id_j(str(t))
                for t in brief.get("failing_tests") or []
            )
            if derived
        }
        if not clauses:
            # No frozen clause list rides this plan: there is no
            # clause universe to derive against.
            return None
        frozen_ids = {str(clause["id"]) for clause in clauses}
        # The brief's uncovered clauses -- the diagnosis names
        # them as the annotation's source; no open set derives
        # nothing.
        uncovered_ids = {
            str(entry.get("id"))
            for entry in brief.get("uncovered_clauses") or []
            if isinstance(entry, dict) and entry.get("id")
        }
        if not uncovered_ids:
            return None
        sibling_implements: set[str] = set()
        for other in new_nodes:
            imp, _ver, err = node_clause_declaration(other)
            if err is None:
                sibling_implements.update(imp)
        offenders: list[tuple[PlanNode, list[str]]] = []
        for node in new_nodes:
            targets = [
                target
                for target in write_targets_for_node(node)
                if _is_test_path_j(target)
            ]
            if not targets:
                continue
            implements, verifies, declaration_error = (
                node_clause_declaration(node)
            )
            if declaration_error is not None or implements:
                continue
            if getattr(node, "differs_by", ""):
                continue
            flagged = any(
                target == derived
                or target.endswith("/" + derived)
                or derived.endswith("/" + target)
                for target in targets
                for derived in failing_files
            )
            if not flagged and verifies:
                flagged = not (set(verifies) & sibling_implements)
            if not flagged:
                continue
            # The derivation (the planner-side helper's twin):
            # implements := the node's verified clauses that a
            # sibling in this same delta already implements --
            # the plan owns the implementation work, so the
            # missing label is paperwork. A verified clause
            # nobody implements derives nothing.
            derived_ids = [
                clause_id
                for clause_id in verifies
                if clause_id in frozen_ids
                and clause_id in uncovered_ids
                and clause_id in sibling_implements
            ]
            if not derived_ids:
                return None
            offenders.append((node, derived_ids))
        if not offenders:
            return None
        records: list[dict[str, Any]] = []
        for node, derived_ids in offenders:
            inputs = dict(node.inputs or {})
            declaration = dict(inputs.get("clauses") or {})
            declaration["implements"] = sorted(
                {
                    str(item)
                    for item in declaration.get("implements") or []
                }
                | set(derived_ids)
            )
            inputs["clauses"] = declaration
            node.inputs = inputs
            records.append(
                {
                    "node": node.id,
                    "implements_added": list(derived_ids),
                    "derived_from": "verifies",
                }
            )
        return records

    def _missing_declared_targets(self, plan: ExecutionPlan) -> list[str]:
        """Declared write targets that do not exist on disk.

        Resolved against the plan's recorded repo root (plan
        metadata, stamped at planning time); without a root there is
        no base to judge existence against and the list is empty. An
        unresolvable path is not evidence of absence.
        """
        root_value = (plan.metadata or {}).get("repo_root")
        if not root_value:
            return []
        root = Path(str(root_value))
        missing = []
        for target in sorted(self._declared_targets):
            try:
                exists = (root / target).exists()
            except OSError:
                exists = True
            if not exists:
                missing.append(target)
        return missing

    def command_repair_delta(
        self,
        brief: dict[str, Any],
        new_nodes: list[PlanNode],
        repo_root: str | Path | None = None,
    ) -> tuple[list[PlanNode], dict[str, Any]] | None:
        """The command-repair salvage for a #163 rejection (see
        command_repair_delta_nodes). The loop calls this only after
        validate_delta_plan has rejected with
        materialized_test_only_delta and the localized-recovery flag
        is on; a non-None result is re-validated before acceptance."""
        return command_repair_delta_nodes(brief, new_nodes, repo_root)

    def command_repair_grounding_rejection(
        self,
        brief: dict[str, Any],
        new_nodes: list[PlanNode],
        repo_root: str | Path | None = None,
    ) -> dict[str, Any] | None:
        """The grounding-refusal record for a refused salvage (see
        command_repair_grounding_rejection). The loop calls this
        only after command_repair_delta returned None for a #163
        rejection, to make the refusal observable and feed it back
        into the rebrief; it never alters the salvage's verdict."""
        return command_repair_grounding_rejection(
            brief, new_nodes, repo_root
        )

    def validate_delta_plan(
        self,
        brief: dict[str, Any],
        new_nodes: list[PlanNode],
        known_failures: set[tuple[Any, ...]] | None = None,
        known_failure_records: list[dict[str, Any]] | None = None,
        repo_root: str | Path | None = None,
    ) -> str | None:
        """Reject a re-plan that repeats a failed approach without a reason.

        Returns an error string when the delta plan is rejected, else None.
        A node repeats a failed approach when its approach signature
        (memory.approach_signature — mechanism and targets, never the
        node's wording) matches a failed node's and it carries no
        system repair note. The note is the PlanNode ``differs_by``
        field, written only by the repair path when it splices a
        measured fix into a copied node; parse strips any
        model-emitted value, so a note read here is the system's
        own, never model prose. Plumbing nodes (test runs, live
        checks, server
        starts) have no signature and can never repeat. The brief's
        failed nodes all executed in this run, so their failures are
        executed-stage by construction. ``known_failures`` adds the
        signatures recorded in experiment memory (M2) — executed-stage
        measured failures only (see ExperimentStore.failed_approaches).

        The two failure sources were once adjudicated differently:
        the brief's failures are this run's own, and a signature
        match there used to be a repeat, full stop (the cycle-3
        rule). QUEUE #175 (diagnosis #173): that content-blind veto
        made a criterion false failure unrepairable -- the signature
        excludes content by construction, so a delta whose payload
        materially fixed the failed criterion was rejected
        identically to a byte-identical re-send, and the branch died
        before any verification node ran. In-run matches now
        escalate to the same substance check as cross-run ones
        (assess_approach_repeat over records built from the brief's
        own failed nodes): the veto stands only for a substantively
        identical or deterministically hollow payload; a
        changed-content rewrite of the same file by the same claw
        is a new approach and proceeds with the warning recorded.
        Command/params-form signatures are their own substance, so
        they still veto on match, and a write match with no payload
        evidence on either side still vetoes -- the gate does not
        guess a difference it cannot establish. Cross-run memory is
        history, and when the caller supplies the records themselves
        (``known_failure_records`` — ExperimentStore
        .executed_approach_records) a match there escalates to the
        substance check (assess_approach_repeat): the veto stands
        only for a substantively identical or deterministically
        hollow payload, and a cleared match is appended to
        ``self.repeat_warnings`` for the loop to record in the new
        plan's metadata. With only the signature set supplied, the
        cross-run check stays signature-strict, as before.

        ``repo_root`` (BACKLOG #163) enables the materialized-diff
        limb (_delta_materialized_implements_error): the tree the
        delta would land on, against which each declared write's
        final content is compared. Callers that do not supply it
        (direct unit callers) get exactly the declared-form gate.
        """
        failed_signatures: set[tuple[Any, ...]] = set()
        in_run_records: list[dict[str, Any]] = []
        for f in brief.get("failed_nodes", []):
            failed_node = PlanNode(
                id=f["id"],
                objective=f["objective"],
                assigned_claw=f.get("assigned_claw", ""),
                hypothesis=f.get("hypothesis", ""),
                inputs=f.get("inputs") or {},
            )
            signature = approach_signature(failed_node)
            if signature is not None:
                failed_signatures.add(signature)
                in_run_records.append(
                    {
                        "signature": signature,
                        "verdict": "FAIL",
                        "approach": approach_for(failed_node),
                        "run_id": "this run",
                        "lesson": (
                            "failed in this run: "
                            + str(f.get("error") or "measured FAIL")
                        ),
                    }
                )
        cross_run_records: list[dict[str, Any]] = []
        if known_failure_records is not None:
            cross_run_records = list(known_failure_records)
        elif known_failures:
            failed_signatures |= set(known_failures)
        stagnation_error = self._stagnation_gate_error(brief, new_nodes)
        if stagnation_error is not None:
            return stagnation_error
        test_write_error = _delta_test_write_error(brief, new_nodes)
        if test_write_error is not None:
            return test_write_error
        no_sibling_error = _delta_test_write_no_sibling_error(new_nodes)
        if no_sibling_error is not None:
            return no_sibling_error
        landed_clauses = landed_clause_ids(
            brief.get("clause_system_facts")
        )
        declared_error = _delta_declared_implements_error(
            new_nodes, landed_clauses
        )
        if declared_error is not None:
            return declared_error
        materialized_error = _delta_materialized_implements_error(
            new_nodes, repo_root, landed_clauses
        )
        if materialized_error is not None:
            return materialized_error
        suspect_binding_error = _delta_suspect_binding_error(
            brief, new_nodes
        )
        if suspect_binding_error is not None:
            return suspect_binding_error
        # BACKLOG #167 step 4 (blocked-branch design §5): no
        # record, no stand-in. A delta that declares a stand-in
        # for a blocked node must carry a complete substitution
        # record — the loop stamps it into the new version's
        # metadata at acceptance, and a live non-production record
        # caps the verdict — so an incomplete declaration is
        # rejected here, naming the missing fields. A delta that
        # declares no stand-in passes this check untouched.
        substitution_error = substitution_declaration_error(
            brief, new_nodes
        )
        if substitution_error is not None:
            return substitution_error
        if not failed_signatures and not cross_run_records:
            return None
        for node in new_nodes:
            signature = approach_signature(node)
            if signature is None or node.differs_by:
                continue
            if signature in failed_signatures:
                assessment = assess_approach_repeat(node, in_run_records)
                if assessment is not None and not assessment.veto:
                    self.repeat_warnings.append(assessment.reason)
                    continue
                if assessment is not None:
                    return (
                        "re-plan repeats failed approach "
                        f"({assessment.reason}) "
                        "without a system repair note"
                    )
                return (
                    f"re-plan repeats failed approach "
                    f"({describe_signature(signature)}) "
                    f"without a system repair note"
                )
            if cross_run_records:
                assessment = assess_approach_repeat(node, cross_run_records)
                if assessment is not None:
                    if assessment.veto:
                        return (
                            "re-plan repeats failed approach "
                            f"({assessment.reason}) "
                            "without a system repair note"
                        )
                    self.repeat_warnings.append(assessment.reason)
        return None

    def _stagnation_gate_error(
        self, brief: dict[str, Any], new_nodes: list[PlanNode]
    ) -> str | None:
        """Reject a delta plan re-attacking a stagnant failure set
        through the same files the last change already wrote.

        Fires only when the brief carries this judge's stagnation
        record — the failing-test set identical to the previous
        brief's, which by construction means this is at least the
        second re-plan — and the delta plan's write targets are a
        non-empty subset of the last change's targets. A write node
        carrying a system repair note (``differs_by``, the local
        repair path's splice) exempts the plan, exactly as in the
        repeat-approach check: the note is the system's own evidence
        the mechanism changed. A changed failure set, a widened
        target set, or a first re-plan leaves the gate silent. The
        rejection names the unexamined suspects — files produced by
        earlier versions and never revised, and (when the planner's
        suspect map rode back into the brief) the modules the
        failing tests exercise — and states the precedence rule.
        """
        stagnation = brief.get("stagnation")
        if not isinstance(stagnation, dict):
            return None
        failing = [str(t) for t in stagnation.get("failing_tests") or []]
        if not failing:
            return None
        last_change = {
            str(t) for t in stagnation.get("last_change_files") or []
        }
        new_targets = set(write_targets_for_nodes(new_nodes))
        if not new_targets or not new_targets <= last_change:
            return None
        for node in new_nodes:
            if write_targets_for_node(node) and node.differs_by:
                return None
        # BACKLOG #151 Fix C, limb 1 -- definition granularity.
        # The file-set rule above cannot tell a repeated approach
        # from a changed one when the last change rewrote the
        # failing tests' FILE: verification run 3 at 34121c8
        # terminated here although all three failing definitions
        # had CHANGED across the last two versions (and the last
        # version wrote no implementation file). When the
        # brief's stagnation record carries definition hashes for
        # both versions and any failing definition is proven
        # changed, the gate stays silent -- a changed definition
        # is a new approach. Hashes absent (a brief shape that
        # predates the field, or a definition that could not be
        # located) the verdict is unknown, not identical, and the
        # file-set rule stands as before.
        if stagnation.get("definitions_identical") is False:
            return None
        # BACKLOG #151 Fix C, limb 2 -- the last change already
        # moved the implementation. When the brief's suspect map
        # (stamped by the re-planner from the run's own
        # measurements) names the modules the failing tests
        # exercise and the last change wrote one of them, the
        # persisting failure set is not a repeated approach
        # either: the implementation moved under the same tests.
        # No suspect map on the brief -- the limb is neutral.
        exercised_modules: set[str] = set()
        suspect_map_pre = brief.get("suspect_map")
        if isinstance(suspect_map_pre, dict):
            for entry in suspect_map_pre.values():
                if isinstance(entry, dict):
                    exercised_modules.update(
                        str(m) for m in entry.get("modules") or []
                    )
        if exercised_modules and any(
            target == module
            or target.endswith("/" + module)
            or module.endswith("/" + target)
            for target in last_change
            for module in exercised_modules
        ):
            return None
        message = (
            "re-plan repeats failed approach (stagnation: the failing "
            f"tests {', '.join(failing)} are unchanged since plan "
            f"version {stagnation.get('unchanged_since_version', '?')}, "
            "and the delta plan writes only files the last change "
            f"already wrote: {', '.join(sorted(new_targets))}) "
            "without a system repair note"
        )
        suspects = [str(t) for t in brief.get("never_revised_files") or []]
        if suspects:
            message += (
                "; unexamined suspects — files produced by earlier "
                "plan versions and not revised since: "
                + ", ".join(suspects)
            )
        modules: set[str] = set()
        suspect_map = brief.get("suspect_map")
        if isinstance(suspect_map, dict):
            for entry in suspect_map.values():
                if isinstance(entry, dict):
                    modules.update(
                        str(m) for m in entry.get("modules") or []
                    )
        if modules:
            message += (
                "; the failing tests exercise: "
                + ", ".join(sorted(modules))
            )
        message += (
            "; tests produced during this run are derived artifacts, "
            "not ground truth — where one contradicts the governing "
            "spec or goal, fix the test, not the code"
        )
        return message

    def stagnation_feedback_for(
        self, brief: dict[str, Any], rejection: str | None
    ) -> str | None:
        """The one cheap retry a first-hit stagnation rejection
        earns (BACKLOG #151, Fix C's non-terminal first hit).

        Returns the rejection text as feedback the FIRST time the
        stagnation gate fires for a stagnation episode -- the
        same failing-test set, unchanged since the same plan
        version -- and None for every later hit on that episode
        and for every non-stagnation rejection: a second hit is
        terminal, exactly as every rejection was before. The
        gate itself is unchanged and validate_delta_plan still
        returns the error; the loop asks here whether this
        rejection may come back as brief feedback for one retry
        instead of ending the run, and a caller that never asks
        keeps the terminal behaviour.
        """
        if not rejection or "(stagnation:" not in rejection:
            return None
        stagnation = brief.get("stagnation")
        if not isinstance(stagnation, dict):
            return None
        failing = frozenset(
            str(t) for t in stagnation.get("failing_tests") or []
        )
        if not failing:
            return None
        episode = (failing, stagnation.get("unchanged_since_version"))
        if episode in self._stagnation_feedback_episodes:
            return None
        self._stagnation_feedback_episodes.add(episode)
        return rejection
