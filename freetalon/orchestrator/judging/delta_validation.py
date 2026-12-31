"""Delta-plan legality guards (test-write, declared/materialized implements, suspect binding)."""

from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any

from ..contract_clauses import (
    clauses_from_metadata,
    landed_clause_ids,
    node_clause_declaration,
)
from ..memory import write_targets_for_node, write_targets_for_nodes
from ..models import ExecutionPlan, PlanNode
from .diagnostics import _is_test_path_j, _test_file_from_test_id_j


def _delta_test_write_error(
    brief: dict[str, Any], new_nodes: list[PlanNode]
) -> str | None:
    """BACKLOG #149 Fix B, defence in depth at the judge's delta gate.

    The planner-side delta validator (test_write_in_delta) judges
    the parse; this is the failing-file backstop on the acceptance
    path the loop actually takes -- validate_delta_plan -- read
    off write_targets_for_nodes: a delta node that writes the very
    test file a brief failing test lives in must declare the
    repair under "implements" or carry a system repair note
    (differs_by). That is the 470f8fa shape exactly (runs 3+4
    rewrote tests/test_logstream_store.py, home of the failing
    tests, under verify labels). Test repairs stay legal when the
    plan owns them (an "implements" declaration); the verify
    label on a rewrite of the failing measurement is what is
    forbidden.
    """
    failing_files = {
        derived
        for derived in (
            _test_file_from_test_id_j(str(t))
            for t in brief.get("failing_tests") or []
        )
        if derived
    }
    if not failing_files:
        return None
    for node in new_nodes:
        targets = [
            target
            for target in write_targets_for_node(node)
            if _is_test_path_j(target)
            and any(
                target == derived
                or target.endswith("/" + derived)
                or derived.endswith("/" + target)
                for derived in failing_files
            )
        ]
        if not targets:
            continue
        implements, _verifies, declaration_error = node_clause_declaration(node)
        if declaration_error is None and implements:
            continue
        if getattr(node, "differs_by", ""):
            continue
        return (
            f"re-plan delta node '{node.id}' writes test file "
            f"'{targets[0]}' -- the file named by the brief's "
            "failing tests -- while declaring no \"implements\" "
            "clauses and carrying no system repair note -- a "
            "verify-labelled node may not rewrite the failing "
            "tests in a delta (#149 Fix B); declare the test "
            "repair under \"implements\" or carry a system "
            "repair note"
        )
    return None


def _delta_test_write_no_sibling_error(
    new_nodes: list[PlanNode],
) -> str | None:
    """BACKLOG #152: plan-level ownership backstop at the delta gate.

    Keeper-adjudicated form of diagnosis check 3: a verify-labelled
    (implements=[]) node that writes a test file is legal only when
    a sibling node in the same delta implements at least one of the
    clauses that test verifies (the campaign authoring shape). With
    NO implementing sibling the write is rejected here regardless
    of new/existing and regardless of the brief's failing_tests --
    the 34121c8 run-1 shape escaped the #149 judge limb precisely
    because its brief carried failing_tests=[] (a timeout-shaped
    failure): its verify-labelled node authored
    tests/test_logstream_server_fast.py, no sibling implemented the
    verified clauses, and the run COMPLETED on that test-only diff.
    Existing-file rewrites under implements=[] stay banned outright
    by the #149 limbs (planner + the failing-file backstop above);
    this limb adds the sibling fact those limbs cannot see. A node
    carrying a system repair note (differs_by) is the system's own
    splice, not a model-authored plan, and stays exempt as in #149.
    """
    for node in new_nodes:
        targets = [
            target
            for target in write_targets_for_node(node)
            if _is_test_path_j(target)
        ]
        if not targets:
            continue
        implements, verifies, declaration_error = node_clause_declaration(node)
        if declaration_error is None and implements:
            continue
        if getattr(node, "differs_by", ""):
            continue
        if not verifies:
            # Unlabelled node: outside check 3's scope (see the
            # planner-side #152 limb) -- no clause is claimed
            # verified, so there is nothing for a sibling to own.
            continue
        sibling_implements: set[str] = set()
        for other in new_nodes:
            if other is node:
                continue
            imp, _ver, err = node_clause_declaration(other)
            if err is None:
                sibling_implements.update(imp)
        if set(verifies) & sibling_implements:
            continue
        return (
            f"re-plan delta node '{node.id}' writes test file "
            f"'{targets[0]}' while declaring no \"implements\" "
            "clauses, and no sibling node in the same plan "
            "implements any of the clause(s) it verifies "
            f"{sorted(verifies)} -- a verify-labelled node may "
            "author a test file only alongside a sibling "
            "implementing the verified clause(s) (#152 plan-level "
            "ownership); add the implementing sibling to the plan "
            "or declare the test work under \"implements\""
        )
    return None


def _delta_declared_implements_error(
    new_nodes: list[PlanNode],
    landed_clauses: set[str] | None = None,
) -> str | None:
    """BACKLOG #155: declared-vs-actual backstop at the delta gate.

    Mirror of the planner-side declared_implements_no_impl_write
    limb, read off write_targets_for_node: a delta in which the
    implements-declaring nodes' written-path union contains no
    non-test file is rejected -- declarations alone never owned a
    test-only diff (the f4b8b61 run-1 v004 shape COMPLETED on
    exactly that). A declaring node carrying a system repair note
    (differs_by) is excluded from the declaring set: the note is
    written only by the repair path and parse strips any
    model-emitted value, so the waiver is bound to the system's
    own stamped channel and cannot be planner-minted. The #149
    owned test repair stays legal when it arrives carrying that
    note; the same shape without one is rejected here.
    """
    declaring: list[PlanNode] = []
    # QUEUE W4 Slice A1 (2026-12-30): mirror of the planner-side
    # fix in planner._delta_declared_implements_errors -- the
    # written-path union is computed over ALL implements-declaring
    # nodes BEFORE the landed-clause exclusion, so an excused
    # node's real implementation write is not erased (run 236
    # attempt 2 / run 240 call 2 shape).
    all_declaring_written: set[str] = set()
    for node in new_nodes:
        implements, _verifies, declaration_error = node_clause_declaration(node)
        if declaration_error is None and implements:
            all_declaring_written.update(write_targets_for_node(node))
            if getattr(node, "differs_by", ""):
                continue
            if landed_clauses and set(implements) <= landed_clauses:
                # Delta legality (2026-12-21): every clause this
                # node declares already landed and PASSed in an
                # earlier version (clause_system_facts), so the
                # node is satisfied / verify-only -- it does not
                # owe a fresh implementation write.
                continue
            declaring.append(node)
    if not declaring:
        return None
    written: set[str] = set()
    for node in declaring:
        written.update(write_targets_for_node(node))
    if any(not _is_test_path_j(path) for path in written):
        return None
    if any(not _is_test_path_j(path) for path in all_declaring_written):
        # A1: an excused declaring node still wrote an
        # implementation file in this delta.
        return None
    if (
        len(declaring) == 1
        and (declaring[0].assigned_claw or "") in ("bash", "shell_exec")
        and not write_targets_for_node(declaring[0])
    ):
        # QUEUE W4 Slice A2 (mirror): the sole declaring node is a
        # non-writing bash verifier and another node in the same
        # delta writes a non-test file -- attribute the
        # declaration to the writing node instead of rejecting.
        # A bash-only declaration with no writing node anywhere,
        # or a sibling writing only a test file, still rejects.
        for node in new_nodes:
            if node is declaring[0]:
                continue
            if any(
                not _is_test_path_j(path)
                for path in write_targets_for_node(node)
            ):
                return None
    ids = ", ".join(sorted(node.id for node in declaring))
    paths = ", ".join(sorted(written)) or "no written paths"
    return (
        "re-plan delta declares \"implements\" clauses on node(s) "
        f"{ids} but the written paths of every "
        f"implements-declaring node are test-only or empty "
        f"({paths}) -- a delta that claims implementation must "
        "write at least one non-test (implementation) file "
        "(declared_implements_no_impl_write, #155); a genuine "
        "test-only repair is legal only through the system's own "
        "repair note (differs_by), which the planner cannot mint"
    )


# ── BACKLOG #163: the materialized-diff backstop ─────────────────────
#
# The three limbs above judge a delta by its DECLARED written paths.
# Verification #6 run 30 (diagnosis B) showed the seam between the
# declaration and the fact: its v003/v004 deltas declared a mixed
# diff (a sibling scaffold node "wrote" freetalon/logstream/
# server.py), but that node's fill reproduced the standing file
# byte-for-byte (content_equals_existing), so the transitions were
# test-only in materialized fact while every declared-form gate
# passed. The keeper's adjudication (TRACKER #162/#163): #155's
# accepted split shape differs from run 30's exactly here — a
# genuine note AND a REAL sibling change — so the acceptance gate
# must judge the materialized diff, not only the declaration.
#
# The materialized diff is computable at this gate: the planner's
# fills complete before a delta reaches validate_delta_plan (parse
# materializes edit-form nodes to full content against the standing
# tree, and the fill loop finishes every prose node), so each
# scaffold node's final content is on the node, and the tree the
# delta would land on is the tree on disk. A scaffold target whose
# composed final content differs from the standing bytes — or that
# does not exist yet — materializes; one whose composed content is
# byte-identical does not. Writes whose content this layer cannot
# prove statically (bash heredocs / redirects / copies, scoped-edit
# payloads the executor applies) count as materialized: the gate
# fires only on a fully provable no-op, never on a guess.

_UNKNOWN_CONTENT = object()


def _tree_bytes(root: Path, target: str) -> bytes | None:
    """The standing bytes of one declared target (None = absent).

    Resolved against the repo root exactly as the loop's version
    snapshots resolve them; an unreadable or non-file path reads
    as absent, the same stance _snapshot_version_tree takes.
    """
    try:
        resolved = root / target
        if resolved.is_file():
            return resolved.read_bytes()
    except OSError:
        pass
    return None


def _node_final_content(node: PlanNode) -> Any:
    """A write node's final content bytes, or _UNKNOWN_CONTENT.

    Only scaffold / file_writer nodes carry their materialized
    content on the node (parse + the fill loop see to that); every
    other form's bytes are the executor's to apply, so this layer
    cannot prove them and must not pretend to.
    """
    if (node.assigned_claw or "") not in ("scaffold", "file_writer"):
        return _UNKNOWN_CONTENT
    content = (node.inputs or {}).get("content")
    if isinstance(content, str):
        return content.encode("utf-8")
    if isinstance(content, bytes):
        return content
    return _UNKNOWN_CONTENT


def _materialized_delta_paths(
    new_nodes: list[PlanNode], repo_root: str | Path
) -> tuple[set[str], set[str]]:
    """(declared targets, materialized targets) for one delta.

    Declared targets are the same write_targets_for_node set the
    declared-form limbs judge. Materialization composes the delta
    in node order over the standing tree — an earlier node's write
    is the next node's baseline, mirroring _materialize_plan_edits'
    sources — and a target materializes when its composed final
    state differs from the standing bytes (or cannot be proven
    byte-identical). The net is what the version's tree diff will
    show; intermediate writes that a later node in the same delta
    undoes do not count.
    """
    root = Path(str(repo_root))
    declared: set[str] = set()
    standing: dict[str, bytes | None] = {}
    composed: dict[str, Any] = {}
    for node in new_nodes:
        for target in write_targets_for_node(node):
            key = target.replace("\\", "/")
            if key.startswith("./"):
                key = key[2:]
            declared.add(key)
            if key not in standing:
                standing[key] = _tree_bytes(root, key)
                composed[key] = standing[key]
            content = _node_final_content(node)
            composed[key] = content
    materialized = {
        key
        for key in declared
        if composed[key] is _UNKNOWN_CONTENT or composed[key] != standing[key]
    }
    return declared, materialized


def _delta_materialized_implements_error(
    new_nodes: list[PlanNode],
    repo_root: str | Path | None,
    landed_clauses: set[str] | None = None,
) -> str | None:
    """BACKLOG #163 (B1): a delta whose MATERIALIZED diff is
    test-only must meet the declared test-only bar.

    Runs after the declared-form limbs in validate_delta_plan and
    fires only on the shape they cannot see: the delta's declared
    written paths include a non-test (implementation) file — the
    claim that carried it past #155 — but that write materializes
    as a byte-identical no-op (content_equals_existing), so the
    only changes the version would actually make are test files.
    Such a delta is legal only on the same terms as a declared
    test-only delta: every node materially writing a test file
    carries the system's repair note (differs_by — the #156 /
    repair-splice channel, which the planner cannot mint). A delta
    that declares no non-test write at all is the declared limbs'
    case, not this one's, and a delta whose materialized diff is
    empty changes nothing and is not a test-only diff.
    """
    if not repo_root:
        return None
    if landed_clauses:
        # Delta legality (2026-12-21, runs 58/59 at bb8925c): when
        # every clause the delta declares as implemented already
        # landed and PASSed in an earlier version, the byte-
        # identical implementation writes (content_equals_existing)
        # are satisfied, and the materialized test-only diff is a
        # verify-only delta -- legal, not a #163 violation. A delta
        # declaring any clause that never landed keeps the full
        # #163 bar below, unchanged.
        declared_impl: set[str] = set()
        for node in new_nodes:
            imp, _ver, decl_err = node_clause_declaration(node)
            if decl_err is None:
                declared_impl.update(imp)
        if declared_impl and declared_impl <= landed_clauses:
            return None
    declared, materialized = _materialized_delta_paths(new_nodes, repo_root)
    if not materialized:
        return None
    if any(not _is_test_path_j(path) for path in materialized):
        return None
    noop_impl = sorted(
        path
        for path in declared
        if not _is_test_path_j(path) and path not in materialized
    )
    if not noop_impl:
        return None
    unnoted_writers = [
        node
        for node in new_nodes
        if not getattr(node, "differs_by", "")
        and any(
            target.replace("\\", "/").removeprefix("./") in materialized
            for target in write_targets_for_node(node)
        )
    ]
    if not unnoted_writers:
        return None
    ids = ", ".join(sorted(node.id for node in unnoted_writers))
    tests = ", ".join(sorted(materialized))
    return (
        "re-plan delta's declared implementation write(s) "
        f"{', '.join(noop_impl)} are byte-identical to the standing "
        "tree (content_equals_existing), so the delta's materialized "
        f"diff is test-only ({tests}) while node(s) {ids} materially "
        "write test files carrying no system repair note -- a delta "
        "whose materialized diff is test-only must meet the same "
        "bar as a declared test-only delta: a system repair note "
        "(differs_by) on the test-writing node(s), or an "
        "implementation write that actually changes the file "
        "(materialized_test_only_delta, #163)"
    )


def _suspect_path_match(target: str, suspect: str) -> bool:
    """Path equality in the #156 stamp's terms: exact, or one a
    "/"-suffixed tail of the other (repo-relative vs absolute
    spellings of the same file)."""
    normalized = target.replace("\\", "/").removeprefix("./")
    key = suspect.replace("\\", "/").removeprefix("./")
    return (
        normalized == key
        or normalized.endswith("/" + key)
        or key.endswith("/" + normalized)
    )


def _delta_suspect_binding_error(
    brief: dict[str, Any], new_nodes: list[PlanNode]
) -> str | None:
    """BACKLOG #164 (A-3): a standing test-suspect determination
    binds the repair aim to the test.

    The brief's suspect map is the system's own determination,
    computed by the re-planner from this run's measurements
    (_replan_diagnostics): an entry carrying test_suspect judges
    the named generated test defective and names it the repair
    target (the #156 note channel exists to authorize exactly
    that repair). Verification #7 run 17 spent ~15 planner
    attempts editing the exercised IMPLEMENTATION against the
    same defect shape another run's determination had judged
    test-suspect -- the determination, when made, was advisory
    text the planner could walk past. This limb makes it bind at
    the acceptance gate, in the same shape as the planner-side
    limb of the same name: a delta that writes implementation
    files but does NOT write any recorded suspect test file is
    rejected. A delta that includes a suspect file (with or
    without implementation writes) is the determined repair and
    passes this limb; a delta writing no implementation file is
    the other limbs' case.

    Scope, stated plainly: the map rides the brief only when
    replan_from_brief stamped it (its diagnostics computed it for
    this brief), so seam-produced deltas -- validated against a
    judge-built brief carrying no map -- are untouched. The
    determination's expiry is the next brief: every brief
    recomputes it from the run's newest measurements, and
    evidence that clears the test (no test_suspect entry) ends
    the binding there. There is no in-brief override -- that is
    what binding means.
    """
    suspect_map = brief.get("suspect_map")
    if not isinstance(suspect_map, dict):
        return None
    suspects: dict[str, str] = {}
    for entry in suspect_map.values():
        if not isinstance(entry, dict):
            continue
        if entry.get("test_suspect") and entry.get("file"):
            suspects[str(entry["file"])] = str(
                entry.get("test_suspect_reason") or ""
            )
    if not suspects:
        return None
    targets = {
        target.replace("\\", "/").removeprefix("./")
        for target in write_targets_for_nodes(new_nodes)
    }
    if any(
        _suspect_path_match(target, suspect)
        for target in targets
        for suspect in suspects
    ):
        return None
    impl_targets = sorted(
        target for target in targets if not _is_test_path_j(target)
    )
    if not impl_targets:
        return None
    files = ", ".join(sorted(suspects))
    reasons = "; ".join(
        sorted({reason for reason in suspects.values() if reason})
    )
    return (
        "re-plan delta writes implementation file(s) "
        f"{', '.join(impl_targets)} but does not write {files}, "
        "which this brief's standing test-suspect determination "
        "names as the repair target"
        + (f" ({reasons})" if reasons else "")
        + " -- the determination binds the repair aim to the "
        "test: include the suspect test file's repair in the "
        "delta, or leave the implementation alone "
        "(suspect_determination_binding, #164); the determination "
        "is recomputed from the run's newest measurements on the "
        "next brief, and evidence that clears the test ends the "
        "binding there"
    )
