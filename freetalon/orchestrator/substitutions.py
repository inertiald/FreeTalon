"""Substitution records: a stand-in for a blocked node, on the record.

BACKLOG #167 step 4 (blocked-branch design §5). Nothing in the loop
swaps a blocked step for a stand-in on its own — the act rides the
ordinary re-plan path: a delta node that stands in for a blocked node
arrives through a re-plan whose brief declares the stand-in, and this
module is the record that declaration must satisfy and the loop then
writes.

The declaration surface is the delta node's ``inputs["substitution"]``
(planner-declared structured data in node inputs — the build #2
``inputs["clauses"]`` precedent). ``replan_from_brief`` writes the
delta's declarations back into the brief on the same write-back
channel as ``replan_clause_coverage``, so a declaration reaches the
judge in the brief, on the node, or both; all three sources are read
through :func:`declared_substitutions` and judged identically.

The record itself is system-written, never model-emitted (the
``responds_to`` precedent): at delta acceptance the loop stamps it
from the declared fields — its own id, timestamp, branch, and the
blocked node's cause — into the new plan version's metadata under
``substitutions`` (metadata is copied forward into every later
version, so the record survives version replacement), and
``_persist_run_state`` mirrors it into the answered branch's record
in run_state.json.

Enforcement lives at the two points the design names:

* **No record, no stand-in.** ``Judge.validate_delta_plan`` rejects
  a delta whose declared stand-in carries no complete record,
  naming the missing or invalid fields
  (:func:`substitution_declaration_error`). An undeclared stand-in
  is a planner defect of the ordinary kind, handled by the ordinary
  brief machinery — the record requirement is what makes the
  declared path the easy path.
* **A live stand-in caps the verdict.** A contract clause served
  only by an active substitution with ``production_allowed: false``
  counts as unverified, not verified
  (:func:`clause_substitution_cap`, applied in the loop's goal
  evaluation), so a run living on a stand-in reaches at most
  PARTIAL for that clause's goal. When the original is restored by
  an ordinary node and verified, the loop marks the record
  ``replaced`` and ordinary verification resumes.

The standing rule the record enforces (the panel's three classes):
local stand-ins (a local database, a local server, a mock) are
allowed and need only the record. External accounts created under
the operator's own identity are allowed only as recorded stand-ins
with ``production_allowed: false``, an expiry, and a line in the
escalation message. Anything that spends money, publishes, or moves
real data is never a substitution — a declaration whose ``cost``
is non-zero is rejected outright; that node parks at its gate
instead.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .contract_clauses import coverage_map

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .models import PlanNode

SUBSTITUTIONS_METADATA_KEY = "substitutions"
DECLARATION_INPUT_KEY = "substitution"

EXPIRY_KINDS = ("on_unblock", "at", "condition")
RECORD_STATUSES = ("active", "replaced", "reverted")

# The fields a declaration must carry, complete, before a stand-in
# may be accepted. ``reason`` and ``production_allowed`` are the two
# deliberate exceptions: the reason defaults to the blocked node's
# own recorded cause (the loop stamps it at acceptance), and
# production_allowed defaults to False — the safe direction is the
# one that needs no declaration.
REQUIRED_DECLARATION_FIELDS = (
    "blocked_node_id",
    "original",
    "substitute",
    "reversible",
    "cost",
    "data_exposure_change",
    "functional_limits",
    "expires_when",
)


def node_substitution_declaration(node: "PlanNode") -> Any:
    """The raw stand-in declaration a delta node carries, or None.

    Present-but-malformed is NOT None: a node that carries the key
    at all has declared a stand-in, and a malformed declaration is
    an incomplete record for validate_delta_plan to reject.
    """
    inputs = node.inputs or {}
    if DECLARATION_INPUT_KEY not in inputs:
        return None
    return inputs.get(DECLARATION_INPUT_KEY)


def declared_substitutions(
    brief: dict[str, Any], new_nodes: list["PlanNode"]
) -> list[dict[str, Any]]:
    """Every stand-in declared for this delta, from all channels.

    Returns one entry per declaring node:
    ``{"node_id": ..., "declaration": <raw declared value>}``.
    Sources, in precedence order: the delta nodes' own
    ``inputs["substitution"]`` (the declaration as emitted), then
    the brief's ``substitutions`` write-back (what
    ``replan_from_brief`` collected from the accepted emission, or
    what a caller stamped into the brief directly — a flat entry
    carrying its fields beside ``node_id`` reads as its own
    declaration). A node named by both is read from its inputs.
    """
    entries: list[dict[str, Any]] = []
    covered: set[str] = set()
    for node in new_nodes:
        raw = node_substitution_declaration(node)
        if raw is not None:
            entries.append({"node_id": node.id, "declaration": raw})
            covered.add(node.id)
    raw_brief = brief.get(SUBSTITUTIONS_METADATA_KEY)
    if isinstance(raw_brief, list):
        for item in raw_brief:
            if not isinstance(item, dict):
                continue
            node_id = item.get("node_id")
            if not isinstance(node_id, str) or not node_id:
                continue
            if node_id in covered:
                continue
            if "declaration" in item:
                declaration = item.get("declaration")
            else:
                declaration = {
                    key: value for key, value in item.items() if key != "node_id"
                }
            entries.append({"node_id": node_id, "declaration": declaration})
            covered.add(node_id)
    return entries


def substitution_declaration_error(
    brief: dict[str, Any], new_nodes: list["PlanNode"]
) -> str | None:
    """The validate_delta_plan check: no record, no stand-in.

    A delta that declares a stand-in but carries no COMPLETE
    substitution record is rejected, with the rejection naming the
    missing or invalid fields. A delta declaring no stand-in at
    all returns None — undeclared stand-ins are ordinary planner
    defects for the ordinary brief machinery, not this check.
    """
    entries = declared_substitutions(brief, new_nodes)
    if not entries:
        return None
    failed_ids = {
        str(entry.get("id"))
        for entry in brief.get("failed_nodes") or []
        if isinstance(entry, dict) and entry.get("id")
    }
    by_id = {node.id: node for node in new_nodes}
    for entry in entries:
        node_id = entry["node_id"]
        declaration = entry["declaration"]
        node = by_id.get(node_id)
        if node is None:
            return (
                f"substitution declared for delta node '{node_id}', "
                "which is not in the delta plan — no complete "
                "substitution record can be written for a stand-in "
                "that does not arrive"
            )
        problems = _declaration_problems(declaration, failed_ids)
        if (
            isinstance(declaration, dict)
            and node.responds_to
            and declaration.get("blocked_node_id")
            and node.responds_to != declaration.get("blocked_node_id")
        ):
            problems.append(
                "blocked_node_id "
                f"'{declaration.get('blocked_node_id')}' does not match "
                f"the node's system binding responds_to "
                f"'{node.responds_to}'"
            )
        if problems:
            blocked = (
                declaration.get("blocked_node_id")
                if isinstance(declaration, dict)
                else None
            )
            return (
                f"delta node '{node_id}' declares a substitution"
                + (f" for '{blocked}'" if blocked else "")
                + " without a complete substitution record: "
                + "; ".join(problems)
            )
    return None


def _declaration_problems(
    declaration: Any, failed_ids: set[str]
) -> list[str]:
    """Field-by-field completeness of one declared stand-in."""
    if not isinstance(declaration, dict):
        return [
            "declaration must be an object carrying the fields: "
            + ", ".join(REQUIRED_DECLARATION_FIELDS)
        ]
    problems: list[str] = []
    blocked = declaration.get("blocked_node_id")
    if not isinstance(blocked, str) or not blocked:
        problems.append("blocked_node_id is missing or empty")
    elif failed_ids and blocked not in failed_ids:
        problems.append(
            f"blocked_node_id '{blocked}' is not one of the brief's "
            "failed nodes — a stand-in answers a node this re-plan "
            "was briefed on"
        )
    for field_name in ("original", "substitute"):
        value = declaration.get(field_name)
        if not isinstance(value, str) or not value.strip():
            problems.append(f"{field_name} is missing or empty")
    if not isinstance(declaration.get("reversible"), bool):
        problems.append("reversible must be declared as a boolean")
    cost = declaration.get("cost")
    if isinstance(cost, bool) or not isinstance(cost, (int, float)):
        problems.append("cost must be declared as a number (expected 0.0)")
    elif cost < 0:
        problems.append("cost must not be negative")
    elif cost > 0:
        problems.append(
            f"cost is {cost}: a stand-in that spends money is never "
            "a substitution — that node parks at its gate instead"
        )
    if not isinstance(declaration.get("data_exposure_change"), bool):
        problems.append(
            "data_exposure_change must be declared as a boolean"
        )
    limits = declaration.get("functional_limits")
    if not isinstance(limits, list) or any(
        not isinstance(item, str) or not item.strip() for item in limits
    ):
        problems.append(
            "functional_limits must be a list of plain-language "
            "strings (an empty list declares no known limits)"
        )
    expires = declaration.get("expires_when")
    if not isinstance(expires, dict):
        problems.append(
            "expires_when must be an object {kind: on_unblock | at | "
            "condition, detail}"
        )
    else:
        if expires.get("kind") not in EXPIRY_KINDS:
            problems.append(
                "expires_when.kind must be one of: "
                + ", ".join(EXPIRY_KINDS)
            )
        detail = expires.get("detail")
        if not isinstance(detail, str) or not detail.strip():
            problems.append("expires_when.detail is missing or empty")
    if "production_allowed" in declaration and not isinstance(
        declaration.get("production_allowed"), bool
    ):
        problems.append("production_allowed must be a boolean")
    if "reason" in declaration:
        reason = declaration.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            problems.append("reason, when declared, must be non-empty")
    return problems


def build_substitution_record(
    declaration: dict[str, Any],
    *,
    node_id: str,
    branch_id: str,
    reason: str,
    plan_version: int,
    recorded_at: str,
) -> dict[str, Any]:
    """Stamp one complete record from a validated declaration.

    System-written fields (id, branch, timestamps, status,
    recorded_by) are the loop's; the declared fields ride verbatim.
    ``reason`` is the blocked node's cause as the loop knows it —
    the declaration's own reason when it carries one, else the
    cause the caller derived from the blocked node and the decision
    that produced this re-plan.
    """
    expires = declaration.get("expires_when") or {}
    return {
        "id": f"sub-{plan_version}-{node_id}",
        "branch_id": branch_id,
        "node_id": node_id,
        "blocked_node_id": str(declaration.get("blocked_node_id") or ""),
        "original": str(declaration.get("original") or ""),
        "substitute": str(declaration.get("substitute") or ""),
        "reason": str(declaration.get("reason") or reason or ""),
        "recorded_at": recorded_at,
        "recorded_by": "loop",
        "reversible": bool(declaration.get("reversible")),
        "cost": float(declaration.get("cost") or 0.0),
        "data_exposure_change": bool(
            declaration.get("data_exposure_change")
        ),
        "functional_limits": [
            str(item) for item in declaration.get("functional_limits") or []
        ],
        "expires_when": {
            "kind": str(expires.get("kind") or ""),
            "detail": str(expires.get("detail") or ""),
        },
        "status": "active",
        "production_allowed": bool(
            declaration.get("production_allowed", False)
        ),
        "plan_version": plan_version,
    }


def substitutions_from_metadata(
    metadata: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """The accumulated substitution records a plan's metadata
    carries, or []. Defensive, like clauses_from_metadata: a
    malformed value means no records, never a crash."""
    if not isinstance(metadata, dict):
        return []
    raw = metadata.get(SUBSTITUTIONS_METADATA_KEY)
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def active_substitution_records(
    metadata: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Records still in force (status ``active``)."""
    return [
        record
        for record in substitutions_from_metadata(metadata)
        if record.get("status", "active") == "active"
    ]


def clause_substitution_cap(
    clause_id: str,
    nodes: list["PlanNode"],
    records: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """The active, non-production record a clause is served ONLY
    by, or None.

    "Served" is the clause's coverage in the plan being judged —
    the nodes that declare they implement or verify it. A serving
    node counts as a stand-in when it CARRIES a substitution
    declaration (the declaration rides the node's inputs through
    plan normalization untouched) and an active record with
    ``production_allowed: false`` answers for that declaration's
    blocked node. Node ids are not identity here: every plan
    version renumbers its nodes, so a later version's node can
    reuse the stand-in's id while being the restored original —
    the declaration, not the id, is what makes a node a stand-in.

    When every serving node present in the plan is such a
    stand-in, the clause's verification is the stand-in's own work
    and counts as unverified. A clause also served by any ordinary
    node, or by a stand-in whose record allows production, is not
    capped; a clause with no serving node in the plan is not this
    check's business (it is unverified already, for its own
    reasons).
    """
    capping = [
        record
        for record in records
        if record.get("status", "active") == "active"
        and not record.get("production_allowed", False)
    ]
    if not capping:
        return None
    by_blocked = {
        str(record.get("blocked_node_id")): record for record in capping
    }
    entry = coverage_map(nodes).get(clause_id) or {
        "implement": [],
        "verify": [],
    }
    by_id = {node.id: node for node in nodes}
    serving = [
        node_id
        for node_id in list(entry["implement"]) + list(entry["verify"])
        if node_id in by_id
    ]
    if not serving:
        return None
    matched: list[dict[str, Any]] = []
    for node_id in serving:
        declaration = node_substitution_declaration(by_id[node_id])
        if not isinstance(declaration, dict):
            return None
        record = by_blocked.get(
            str(declaration.get("blocked_node_id") or "")
        )
        if record is None:
            return None
        matched.append(record)
    return matched[0]
