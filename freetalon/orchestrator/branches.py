"""Branch registry: the plan as a tree, the loop as a walk over it.

BACKLOG #167 step 1 (2026-12-11). The executor already runs every
reachable branch of a plan in a pass; what killed runs was the
judge/loop layer judging the plan as one unit — one whole-plan
verdict, one run-global re-plan budget. This module is the explicit
data structure that layer was missing:

THE TREE (the registry). A plan is a forest. Each root (a node with
no dependencies) heads one branch; a node belongs to the branch of
its root ancestor(s). The registry precomputes, for every node: its
parent edges, its children, its transitive descendants, and its root
ancestors — so "the branch rooted at R" is a lookup, not a search.

    plan forest                branch key of each node
    ───────────                ───────────────────────
    A ── A1 ── A2              A, A1, A2        -> "A"
    B ── B1                    B, B1            -> "B"
    C (merges A2 + B1)         C                -> "A+B"

THE WALK (the loop). Execution and judgment walk this tree:

  * the executor's wave scheduler visits every node whose
    dependencies are COMPLETED — independent branches are visited
    regardless of what happened in a sibling branch;
  * a node that must wait on external input (an OTP, an approval —
    anything the system cannot supply itself) is PARKED, not
    FAILED: parking is a state of that one node, it spends no
    re-plan budget, and it is not evidence about the work;
  * every not-yet-run transitive dependent of a parked node is
    WAITING — it waits on the parked node, it does not fail;
  * every not-yet-run transitive dependent of a node whose branch
    closed for good is SKIPPED — terminal, with the closing
    ancestor and its cause recorded on the node (``apply_skipped``);
  * the judge renders one verdict PER BRANCH (``branch_verdicts``)
    and charges re-plans PER BRANCH (``Judge.replans_by_branch``):
    a parked branch's verdict is "parked" and its budget charge is
    always zero.

No new gates: parking is a state, not a check. Nothing in this
module approves, denies, or blocks; it records where the walk
stopped and why, so the rest of the tree can finish.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from freetalon.orchestrator.models import ExecutionPlan, PlanNode, PlanStatus

# Ancestor states that park a dependent: the node itself is waiting on
# external input, so everything downstream of it waits too.
PARKING_ANCESTOR_STATES = frozenset(
    {PlanStatus.PARKED, PlanStatus.AWAITING_APPROVAL}
)

# Node states in which a node will not run again in this plan version
# without outside action; a pass can settle with these present.
SETTLED_STATES = frozenset(
    {
        PlanStatus.COMPLETED,
        PlanStatus.FAILED,
        PlanStatus.CANCELLED,
        PlanStatus.NEEDS_TOOL,
        PlanStatus.PARKED,
        PlanStatus.SKIPPED,
        PlanStatus.INCONCLUSIVE,
    }
)




@dataclass
class BranchRegistry:
    """The plan forest, precomputed: parents, children, descendants,
    and the root ancestor(s) that name each node's branch."""

    roots: list[str]
    children: dict[str, list[str]] = field(default_factory=dict)
    parents: dict[str, list[str]] = field(default_factory=dict)
    descendants: dict[str, list[str]] = field(default_factory=dict)
    root_ancestors: dict[str, tuple[str, ...]] = field(default_factory=dict)

    def branch_key(self, node_id: str) -> str:
        """The branch a node belongs to: its root ancestor id, or the
        '+'-joined root ids for a merge node fed by several roots."""
        roots = self.root_ancestors.get(node_id, ())
        return "+".join(roots) if roots else node_id

    def branch_members(self, plan: ExecutionPlan, branch_key: str) -> list[PlanNode]:
        return [n for n in plan.nodes if self.branch_key(n.id) == branch_key]

    def branch_keys(self, plan: ExecutionPlan) -> list[str]:
        seen: list[str] = []
        for node in plan.nodes:
            key = self.branch_key(node.id)
            if key not in seen:
                seen.append(key)
        return seen


def build_registry(plan: ExecutionPlan) -> BranchRegistry:
    """Draw the tree: index a plan's DAG as a forest of branches."""
    node_ids = [n.id for n in plan.nodes]
    id_set = set(node_ids)
    parents: dict[str, list[str]] = {}
    children: dict[str, list[str]] = {nid: [] for nid in node_ids}
    for node in plan.nodes:
        deps = [d for d in node.depends_on if d in id_set]
        parents[node.id] = deps
        for dep in deps:
            children[dep].append(node.id)
    roots = [nid for nid in node_ids if not parents[nid]]

    descendants: dict[str, list[str]] = {}
    for nid in node_ids:
        ordered: list[str] = []
        stack = list(children[nid])
        seen: set[str] = set()
        while stack:
            cur = stack.pop(0)
            if cur in seen:
                continue
            seen.add(cur)
            ordered.append(cur)
            stack.extend(children[cur])
        descendants[nid] = ordered

    root_ancestors: dict[str, tuple[str, ...]] = {}
    for nid in node_ids:
        found: list[str] = []
        stack = [nid]
        seen = set()
        while stack:
            cur = stack.pop()
            if cur in seen:
                continue
            seen.add(cur)
            if not parents[cur]:
                if cur not in found:
                    found.append(cur)
            else:
                stack.extend(parents[cur])
        root_ancestors[nid] = tuple(sorted(found))

    return BranchRegistry(
        roots=roots,
        children=children,
        parents=parents,
        descendants=descendants,
        root_ancestors=root_ancestors,
    )


def park_node(plan: ExecutionPlan, node_id: str, reason: str) -> list[str]:
    """Park one node on external input and set its dependents WAITING.

    Returns the ids whose state changed (the parked node first).
    The parked node spends no budget and carries no failure: its
    ``error`` is untouched and the reason rides on ``park_reason``.
    Nodes already settled (completed/failed/…) are never rewritten.
    """
    registry = build_registry(plan)
    node_map = plan.node_map()
    changed: list[str] = []
    node = node_map.get(node_id)
    if node is None:
        return changed
    if node.status not in SETTLED_STATES:
        node.status = PlanStatus.PARKED
        node.park_reason = reason
        changed.append(node.id)
    for dep_id in registry.descendants.get(node_id, []):
        dep = node_map[dep_id]
        if dep.status in (PlanStatus.DRAFT, PlanStatus.READY, PlanStatus.WAITING):
            dep.status = PlanStatus.WAITING
            dep.park_reason = f"waiting on parked node {node_id}: {reason}"
            changed.append(dep.id)
    plan.touch()
    return changed


def apply_waiting(plan: ExecutionPlan) -> list[str]:
    """Mark every un-run node downstream of a parked (or gate-paused)
    node as WAITING. Called at the end of an executor pass so the
    persisted plan accounts for the parked branch's remainder —
    waiting, with a recorded reason — instead of stranding those
    nodes in DRAFT/READY. Returns the ids changed."""
    registry = build_registry(plan)
    node_map = plan.node_map()
    changed: list[str] = []
    for node in plan.nodes:
        if node.status not in PARKING_ANCESTOR_STATES:
            continue
        reason = node.park_reason or (
            "awaiting approval"
            if node.status == PlanStatus.AWAITING_APPROVAL
            else "waiting on external input"
        )
        for dep_id in registry.descendants.get(node.id, []):
            dep = node_map[dep_id]
            if dep.status in (PlanStatus.DRAFT, PlanStatus.READY):
                dep.status = PlanStatus.WAITING
                dep.park_reason = f"waiting on parked node {node.id}: {reason}"
                changed.append(dep.id)
    if changed:
        plan.touch()
    return changed


def apply_skipped(
    plan: ExecutionPlan, causes: dict[str, str] | None = None
) -> list[str]:
    """Mark every un-run node stranded behind a closed ancestor SKIPPED.

    BACKLOG #167 (design §1's sweep): when a branch closes for good —
    an ancestor failed terminally or was cancelled — the descendants
    that never ran are not left in DRAFT/READY with no state of their
    own. Each becomes SKIPPED (terminal), and its ``error`` names the
    nearest closed ancestor and the cause it closed with, so the
    summary, the branch record, and the operator message account for
    every node instead of noting an absence. The sweep is transitive:
    a node skipped by this pass closes its own dependents under the
    same reason. Nodes downstream of a PARKED ancestor are NOT
    skipped — they WAITING (see apply_waiting); a parked branch has a
    live path back, a closed one does not.

    ``causes`` maps a closing node's id to the cause text it closed
    with (the judge's failure class and reason, as the loop recorded
    them); a closing node with no entry falls back to its own error
    text, then its status. Returns the ids changed, in plan order.
    """
    causes = causes or {}
    node_map = plan.node_map()
    changed: list[str] = []

    def closing_ancestor(node: PlanNode) -> PlanNode | None:
        """The terminal node this node's chain closes behind: the
        nearest FAILED/CANCELLED ancestor, looking through SKIPPED
        nodes (a skipped node is transparent — the terminal node
        behind it is the root cause) and through un-run nodes. A
        chain that reaches a SKIPPED node but no terminal node
        behind it (a record written by an earlier sweep of a plan
        since replaced) names that SKIPPED node instead."""
        seen: set[str] = set()
        stack = list(node.depends_on)
        skipped_seen: PlanNode | None = None
        while stack:
            current_id = stack.pop(0)
            if current_id in seen:
                continue
            seen.add(current_id)
            current = node_map.get(current_id)
            if current is None:
                continue
            if current.status in (
                PlanStatus.FAILED,
                PlanStatus.CANCELLED,
            ):
                return current
            if current.status == PlanStatus.SKIPPED:
                if skipped_seen is None:
                    skipped_seen = current
                stack.extend(current.depends_on)
                continue
            if current.status in PARKING_ANCESTOR_STATES:
                continue  # a parked chain waits; it does not close
            stack.extend(current.depends_on)
        return skipped_seen

    # Iterate to a fixpoint: skipping one node can strand its own
    # dependents, which the next pass of the sweep then closes.
    progress = True
    while progress:
        progress = False
        for node in plan.nodes:
            if node.status not in (PlanStatus.DRAFT, PlanStatus.READY):
                continue
            ancestor = closing_ancestor(node)
            if ancestor is None:
                continue
            cause = (
                causes.get(ancestor.id)
                or ancestor.error
                or f"closed ({ancestor.status.value})"
            )
            node.status = PlanStatus.SKIPPED
            node.error = f"skipped: ancestor {ancestor.id} closed ({cause})"
            changed.append(node.id)
            progress = True
    if changed:
        plan.touch()
    return changed


def branch_verdicts(plan: ExecutionPlan, key_fn=None) -> dict[str, dict]:
    """One verdict per branch — the loop's per-branch accounting.

    Verdict precedence inside a branch: failed > parked > waiting >
    running > completed. A branch is "completed" only when every one
    of its nodes completed; "parked" names the branch whose walk
    stopped on external input (its un-run remainder is WAITING and
    listed, never silently absent).

    ``key_fn`` (BACKLOG #167 step 2) optionally overrides the key a
    node groups under — the loop's run-state persistence passes one
    so a delta node answering an earlier version's failure joins
    that failure's branch instead of starting a new one. With no
    key_fn the registry's own key is used, exactly as before.
    """
    registry = build_registry(plan)
    key_of = key_fn or (lambda node: registry.branch_key(node.id))
    groups: dict[str, list[PlanNode]] = {}
    for node in plan.nodes:
        groups.setdefault(key_of(node), []).append(node)
    verdicts: dict[str, dict] = {}
    for key, members in groups.items():
        by_status: dict[str, list[str]] = {}
        for node in members:
            by_status.setdefault(node.status.value, []).append(node.id)
        statuses = {n.status for n in members}
        if PlanStatus.FAILED in statuses or PlanStatus.NEEDS_TOOL in statuses:
            verdict = "failed"
        elif PlanStatus.PARKED in statuses:
            verdict = "parked"
        elif PlanStatus.AWAITING_APPROVAL in statuses:
            verdict = "awaiting_approval"
        elif PlanStatus.WAITING in statuses:
            verdict = "waiting"
        elif PlanStatus.CANCELLED in statuses:
            verdict = "cancelled"
        elif PlanStatus.INCONCLUSIVE in statuses:
            verdict = "inconclusive"
        elif PlanStatus.SKIPPED in statuses:
            # The branch's remainder was closed out by the sweep:
            # it did not complete, and the skipped nodes' errors
            # name the ancestor that closed it.
            verdict = "skipped"
        elif statuses and statuses <= {PlanStatus.COMPLETED}:
            verdict = "completed"
        else:
            verdict = "running"
        verdicts[key] = {
            "verdict": verdict,
            "nodes": [n.id for n in members],
            "by_status": by_status,
            "park_reasons": {
                n.id: n.park_reason for n in members if n.park_reason
            },
        }
    return verdicts
