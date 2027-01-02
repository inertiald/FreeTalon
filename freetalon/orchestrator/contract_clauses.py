"""Contract clauses: a frozen requirement list, bound to plans.

Campaign build #3 (2026-11-23). The frontier panel (Gemini /
GPT-6 Luna / ChatGPT, unanimous) and ten exam arms agree on the
missing object: the loop must not control the evidence for its
own PASS. A goal-named contract (e.g. freetalon/pairing/
CONTRACT.md) sat in the prompts verbatim for ten arms while the
same three spec corners were missed every time — presence is not
enforcement. This module compiles the contract into obligations:

1. EXTRACTION — one clause per ``## `` section of the goal-named
   spec, with a stable ID (``C<nn>-<slug>``). Deterministic for a
   fixed contract text: same input, same list, byte for byte. The
   list is stamped into plan metadata by the planner under
   ``contract_clauses`` (system-owned, like ``module_contract``);
   the loop's models cannot edit it.
2. MAPPING — the planner declares, per node, ``inputs["clauses"]
   = {"implements": [...], "verifies": [...]}``. Validation
   (planner, gated like build #2's authorship rules) requires
   every clause to be implemented by at least one node and
   verified by at least one node, with no invented IDs.
3. PROBES — deterministic checks run by the loop after each
   version, outside the model's self-written tests: declared
   files exist; a contract requiring defined behavior for
   non-GET/POST methods (it pins ``405``) has a handler surface
   that provides it. Build #6 adds LIVE probes: a contract
   family's registered runner may exercise the produced code
   for real (the pairing runner boots the shipped server in a
   subprocess and runs its pinned HTTP flows) under a hard
   deadline, recording outcomes in the same record shape — the
   static probes cannot see a server that hangs or answers 400.
   BACKLOG #91 adds one more static probe, scoped to the
   underspecified-spec family: when a contract's Silence clause
   directs data-preserving defaults for unpinned behavior and a
   clause declares a ``Duplicate*`` error, the produced package
   must contain a raise site for that error — six straight
   holdout runs (r2-02, passes 2-7) defined the declared
   duplicate error, never raised it, and silently accepted a
   second record for a duplicate submission.
4. STATES — per clause: verified / failed / unverified / waived,
   computed from the coverage declarations, node outcomes, and
   probe results. The judge's re-plan brief carries the
   unverified ones; the loop's verdict gate refuses a PASS while
   any clause is neither verified nor explicitly waived.

Stdlib only. Everything here is a pure function of its inputs —
the extraction, the probes, and the state computation never call
a model and never write.
"""

from __future__ import annotations

import ast
import http.client
import importlib.util
import json
import os
import re
import select
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .models import PlanNode
    from .repo_index import SpecDocument

# BACKLOG #96: criterion types that check presence/content only,
# never behaviour. A verification node carrying only these cannot
# verify a clause (see clause_states.node_passed).
_PRESENCE_ONLY_CRITERION_TYPES = frozenset({"file_exists", "file_matches"})

CLAUSES_METADATA_KEY = "contract_clauses"
PROBE_RESULTS_METADATA_KEY = "contract_probe_results"
WAIVERS_METADATA_KEY = "contract_clause_waivers"

_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_BACKTICK_RE = re.compile(r"`([^`]+)`")
_PY_FILE_RE = re.compile(r"[A-Za-z0-9_./-]+\.py\b")
_PYTHON_M_RE = re.compile(r"python\s+-m\s+([A-Za-z_][A-Za-z0-9_.]*)")
_SLUG_STRIP_RE = re.compile(r"[^a-z0-9]+")
_CLAUSE_NUMBER_RE = re.compile(r"C(\d+)")

# HTTP methods beyond GET/POST whose handler (or an equivalent
# dispatch) proves the method surface is deliberate, not the
# BaseHTTPRequestHandler 501 default.
_EXTRA_METHOD_HANDLERS = ("do_PUT", "do_DELETE", "do_PATCH", "do_HEAD", "do_OPTIONS")


def _slugify(heading: str) -> str:
    slug = _SLUG_STRIP_RE.sub("-", heading.lower()).strip("-")
    return slug[:48].strip("-") or "section"


def _declared_files(section_text: str, spec_path: str) -> list[str]:
    """The .py files a contract section declares, repo-relative.

    Sources: backtick spans naming a ``.py`` path (a token with a
    "/" is repo-relative as written; a bare filename resolves
    against the spec's directory), and the entry-point rule — a
    ``python -m <dotted.package>`` invocation declares the
    package's ``__main__.py`` (the file the invocation requires,
    whether or not the contract names it literally).
    """
    spec_dir = PurePosixPath(spec_path).parent.as_posix()
    found: list[str] = []
    for span in _BACKTICK_RE.findall(section_text):
        for token in _PY_FILE_RE.findall(span):
            token = token.lstrip("./") if token.startswith("./") else token
            if "/" in token:
                candidate = token
            elif spec_dir in ("", "."):
                candidate = token
            else:
                candidate = f"{spec_dir}/{token}"
            if candidate not in found:
                found.append(candidate)
    for dotted in _PYTHON_M_RE.findall(section_text):
        candidate = dotted.replace(".", "/") + "/__main__.py"
        if candidate not in found:
            found.append(candidate)
    return found


def extract_clauses(spec: "SpecDocument", *, id_prefix: str = "") -> list[dict[str, Any]]:
    """The frozen clause list for one goal-named spec document.

    One clause per ``## `` section, in document order. The
    preamble before the first section heading is framing, not an
    obligation list, and yields no clause. Deterministic: the
    same spec text always yields the same records.
    """
    sections: list[tuple[str, list[str]]] = []
    heading: str | None = None
    body: list[str] = []
    for line in spec.text.splitlines():
        match = _HEADING_RE.match(line)
        if match:
            if heading is not None:
                sections.append((heading, body))
            heading = match.group(1)
            body = [line]
        elif heading is not None:
            body.append(line)
    if heading is not None:
        sections.append((heading, body))
    clauses: list[dict[str, Any]] = []
    for position, (section_heading, lines) in enumerate(sections, start=1):
        text = "\n".join(lines).strip()
        clause_id = f"{id_prefix}C{position:02d}-{_slugify(section_heading)}"
        clauses.append(
            {
                "id": clause_id,
                "spec": spec.path,
                "heading": section_heading,
                "text": text,
                "declared_files": _declared_files(text, spec.path),
                "method_surface": "405" in text,
            }
        )
    return clauses


def clauses_for_specs(specs: list["SpecDocument"]) -> list[dict[str, Any]]:
    """The combined frozen list for every goal-named spec.

    With a single spec (the common case) IDs are bare. With
    several, each spec's IDs are prefixed with its file stem so
    IDs stay unique across documents.
    """
    clauses: list[dict[str, Any]] = []
    multi = len(specs) > 1
    for spec in specs:
        prefix = ""
        if multi:
            stem = PurePosixPath(spec.path).stem
            prefix = f"{_slugify(stem)}-"
        clauses.extend(extract_clauses(spec, id_prefix=prefix))
    return clauses


class FrozenClausePreflightError(ValueError):
    """A planner-family freeze/preflight found a zero-length frozen list."""


def frozen_clause_preflight_warnings(
    specs: list["SpecDocument"], *, planner_family: bool = True
) -> list[str]:
    """Freeze-gate check (H4-B, 2026-12-31): run the real extractor
    (``clauses_for_specs`` -> ``extract_clauses``) over the goal-named
    specs a planner-family task will be judged against, and warn on
    a zero-length frozen list.

    A heading-less spec (h4-p1: a numbered list, no ``## `` headings)
    extracts to ``[]``; before H4-B the planner treated that empty
    list as supplied and rejected every clause ID the model declared
    against it -- an unwinnable planning trap, diagnosed in
    stewbert/tracking/h4-followup-b-empty-clause-list-diagnosis-2026-12-31.md.
    The product guard now treats ``[]`` as unsupplied, so this check
    is a warning for authoring/freeze time, not a planning gate: it
    names the mismatch while there is still time to re-author the
    spec with ``## `` headings. Non-planner families and tasks with
    no goal-named specs have no frozen list to check and warn never.
    """
    if not planner_family or not specs:
        return []
    if clauses_for_specs(specs):
        return []
    named = ", ".join(spec.path for spec in specs)
    return [
        "frozen clause preflight: goal-named spec(s) "
        f"{named} extract to 0 contract clauses (no '## ' section "
        "headings) for a planner-family task; the plan will run "
        "without clause coverage -- re-author the spec with '## ' "
        "headings per obligation if clause coverage is intended"
    ]


def require_nonempty_frozen_clauses(
    specs: list["SpecDocument"],
    *,
    planner_family: bool = True,
    task_label: str = "",
) -> list[dict[str, Any]]:
    """The refusing form of the freeze-gate check: return the frozen
    list, or raise FrozenClausePreflightError on a zero-length list
    for a planner-family task. Cohort freeze tooling that requires
    clause coverage calls this; a zero-length list there is an
    authoring defect, not a task the cohort should spend draws on.
    """
    warnings = frozen_clause_preflight_warnings(
        specs, planner_family=planner_family
    )
    if warnings:
        label = f"{task_label}: " if task_label else ""
        raise FrozenClausePreflightError(label + warnings[0])
    return clauses_for_specs(specs)


def clauses_from_metadata(metadata: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The frozen clause list a plan's metadata carries, or [].

    Defensive: metadata is caller input on hand-built plans, so a
    malformed value means no clauses, never a crash.
    """
    if not isinstance(metadata, dict):
        return []
    raw = metadata.get(CLAUSES_METADATA_KEY)
    if not isinstance(raw, list):
        return []
    clauses = []
    for item in raw:
        if isinstance(item, dict) and isinstance(item.get("id"), str):
            clauses.append(item)
    return clauses


# ── Coverage mapping ────────────────────────────────────────────────


def node_clause_declaration(node: "PlanNode") -> tuple[list[str], list[str], str | None]:
    """One node's (implements, verifies, error) clause declaration.

    The declaration rides ``inputs["clauses"]`` (the build #2
    "edits" precedent: planner-declared structured data in node
    inputs). Absent is a valid empty declaration; a present but
    malformed value is an error the author must fix.
    """
    inputs = node.inputs or {}
    raw = inputs.get("clauses")
    if raw is None:
        return [], [], None
    if not isinstance(raw, dict):
        return [], [], (
            f"node '{node.id}': inputs.clauses must be an object "
            '{"implements": [clause ids], "verifies": [clause ids]}'
        )
    parsed: dict[str, list[str]] = {}
    for role in ("implements", "verifies"):
        value = raw.get(role) or []
        if not isinstance(value, list) or any(
            not isinstance(item, str) or not item for item in value
        ):
            return [], [], (
                f"node '{node.id}': inputs.clauses.{role} must be an "
                "array of clause id strings"
            )
        parsed[role] = list(dict.fromkeys(value))
    return parsed["implements"], parsed["verifies"], None


def _clause_has_probes(clause: dict[str, Any]) -> bool:
    """True when the system's probes mechanically check this clause.

    Mirrors run_contract_probes' static surface: a clause with
    declared files or a pinned method surface produces probe
    records; a clause with neither rides its verification node
    alone (BACKLOG #113, Fix B).
    """
    return bool(clause.get("declared_files")) or bool(
        clause.get("method_surface")
    ) or _notes_clause_key(clause) is not None \
        or _notes_baseline_clause_key(clause) is not None


def _node_is_presence_only(node: "PlanNode") -> bool:
    """True when a node's criteria are ALL presence/content checks.

    The #96 rule from clause_states.node_passed, mirrored for
    plan-time validation (BACKLOG #113, Fix B): file_exists /
    file_matches prove the artifact exists, never the behaviour.
    A node with no criteria is not presence-only.
    """
    criteria = node.criteria or []
    return bool(criteria) and all(
        isinstance(c, dict)
        and str(c.get("type", "")) in _PRESENCE_ONLY_CRITERION_TYPES
        for c in criteria
    )


def _clause_number_token(clause_id: str) -> str | None:
    """The C<NN> token an id carries, or None (build #28).

    Frozen ids are ``C{position:02d}-{slug}`` (extract_clauses),
    optionally behind a multi-spec prefix; the number is the
    first C<digits> run in the id.
    """
    match = _CLAUSE_NUMBER_RE.search(clause_id)
    return match.group(0) if match else None


def normalize_clause_id_declarations(
    nodes: list["PlanNode"], clauses: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """Repair truncated clause ids in node declarations (build #28).

    Arm #36: the re-plan's best attempt declared the frozen
    clauses C02/C07 in truncated form (C02-status-vocabulary for
    C02-status-vocabulary-exact-strings-no-synonyms) and was
    rejected exactly as if it had invented them — no seam
    normalized an emitted id against the frozen set. An emitted
    id that is not frozen but is a STRICT PREFIX of exactly one
    frozen id names that clause unambiguously, so parse rewrites
    it in place, before validation judges the attempt (the
    builds #11/#26 deterministic-correction seam), and returns
    one record per repair: {node, role, from, to}.

    The invariant is fabrication, not generosity: a prefix of
    zero or of two or more frozen ids is left exactly as emitted
    (it stays the unknown-id error below), an exact frozen id is
    untouched, and a re-slugged id — the clause number kept, the
    slug invented, as in arm #36's C12-node-self-registration —
    is not a prefix of anything and is never normalized: a
    clause counts only when its declaration is real. Malformed
    declarations (a flat list, a non-string entry) are likewise
    left for node_clause_declaration to judge.
    """
    frozen = [str(clause["id"]) for clause in clauses]
    known = set(frozen)
    records: list[dict[str, Any]] = []
    for node in nodes:
        inputs = node.inputs or {}
        if not isinstance(inputs, dict):
            continue
        raw = inputs.get("clauses")
        if not isinstance(raw, dict):
            continue
        for role in ("implements", "verifies"):
            value = raw.get(role)
            if not isinstance(value, list):
                continue
            repaired: list[Any] = []
            changed = False
            for item in value:
                if isinstance(item, str) and item and item not in known:
                    candidates = [
                        frozen_id
                        for frozen_id in frozen
                        if frozen_id.startswith(item)
                    ]
                    if len(candidates) != 1:
                        # BACKLOG #113 defense in depth: a
                        # multi-spec re-extraction prefixes a frozen
                        # bare id with a spec stem (contract-C01-...
                        # for C01-...); an emitted id whose tail after
                        # a "<stem>-" prefix uniquely equals one
                        # frozen id names that clause unambiguously.
                        candidates = [
                            frozen_id
                            for frozen_id in frozen
                            if item.endswith("-" + frozen_id)
                        ]
                    if len(candidates) == 1:
                        records.append(
                            {
                                "node": node.id,
                                "role": role,
                                "from": item,
                                "to": candidates[0],
                            }
                        )
                        repaired.append(candidates[0])
                        changed = True
                        continue
                repaired.append(item)
            if changed:
                raw[role] = list(dict.fromkeys(repaired))
    return records


def _unknown_clause_id_error(
    node_id: str, clause_id: str, clauses: list[dict[str, Any]]
) -> str:
    """The unknown-clause-id plan error (builds #3/#7; #28 hint).

    When the invented id's clause number matches exactly one
    frozen id's number — arm #36's re-slugged C10-make-server
    for the frozen C10-server-construction-server-py — the error
    names that frozen id verbatim and states the copy-verbatim
    rule, so one repair round can answer it (the build #27
    fact-carrying pattern). With no number twin, or an ambiguous
    one, the text is byte-identical to before this build.
    """
    known = sorted(str(clause["id"]) for clause in clauses)
    message = (
        f"node '{node_id}' declares contract clause "
        f"{clause_id!r}, which is not in the frozen clause "
        f"list ({', '.join(known)}) — clause ids "
        "are system-extracted from the contract and cannot "
        "be invented"
    )
    token = _clause_number_token(clause_id)
    if token is not None:
        twins = [
            frozen_id
            for frozen_id in known
            if _clause_number_token(frozen_id) == token
        ]
        if len(twins) == 1:
            message += (
                f" — the frozen clause numbered {token} is "
                f"{twins[0]!r}: copy clause ids verbatim from the "
                "frozen list; never re-derive an id from its "
                "number or heading"
            )
    return message


def coverage_map(nodes: list["PlanNode"]) -> dict[str, dict[str, list[str]]]:
    """clause id -> {"implement": [node ids], "verify": [node ids]}."""
    coverage: dict[str, dict[str, list[str]]] = {}
    for node in nodes:
        implements, verifies, _error = node_clause_declaration(node)
        for clause_id in implements:
            coverage.setdefault(clause_id, {"implement": [], "verify": []})[
                "implement"
            ].append(node.id)
        for clause_id in verifies:
            coverage.setdefault(clause_id, {"implement": [], "verify": []})[
                "verify"
            ].append(node.id)
    return coverage


def clause_coverage_errors(
    nodes: list["PlanNode"], clauses: list[dict[str, Any]]
) -> list[str]:
    """Plan errors for the clause-mapping rule (campaign build #3).

    Every frozen clause must be implemented by at least one node
    and verified by at least one (other or same) node; invented
    clause IDs and malformed declarations are errors. Runs only
    under build #2's authored gating in the planner's collector.
    """
    errors: list[str] = []
    known = {str(clause["id"]) for clause in clauses}
    for node in nodes:
        implements, verifies, error = node_clause_declaration(node)
        if error is not None:
            errors.append(error)
            continue
        for clause_id in implements + verifies:
            if clause_id not in known:
                errors.append(
                    _unknown_clause_id_error(node.id, clause_id, clauses)
                )
    coverage = coverage_map(nodes)
    nodes_by_id = {node.id: node for node in nodes}
    for clause in clauses:
        clause_id = str(clause["id"])
        entry = coverage.get(clause_id) or {"implement": [], "verify": []}
        if not entry["implement"]:
            errors.append(
                f"contract clause {clause_id} ({clause.get('heading')}) "
                "has no implementation node — declare it in the "
                '"implements" list of the node that implements it '
                '(inputs.clauses)'
            )
        if not entry["verify"]:
            errors.append(
                f"contract clause {clause_id} ({clause.get('heading')}) "
                "has no verification node — declare it in the "
                '"verifies" list of the node whose tests or checks '
                "prove it (inputs.clauses)"
            )
        elif entry["verify"] and not _clause_has_probes(clause) and all(
            _node_is_presence_only(nodes_by_id[nid])
            for nid in entry["verify"]
            if nid in nodes_by_id
        ):
            # BACKLOG #113 Fix B (mirrors #96 at acceptance time):
            # a presence-only node cannot satisfy "verifies" for a
            # probe-less clause — the verdict side already refuses
            # it, so the plan is rejected here, naming the fix.
            errors.append(
                f"contract clause {clause_id} ({clause.get('heading')}) "
                "is verified only by presence-only node(s) "
                f"({', '.join(entry['verify'])}): a node whose "
                "criteria are all file_exists/file_matches proves "
                "the artifact exists, not the behaviour, and this "
                "clause has no system probe — declare it in the "
                '"verifies" list of the node that runs the tests '
                "or checks that prove it (inputs.clauses)"
            )
    return errors



def _method_surface_guidance_lines(
    clauses: list[dict[str, Any]],
) -> list[str]:
    """Generation steering for a contract that pins 405 (build #25).

    The probes have judged the method surface since builds
    #23/#24 — the static handler-surface check and the live
    method matrix — but build #24's screening showed a run whose
    re-plan budget was consumed by an unrelated failure shipping
    a do_GET/do_POST-only server: the fact existed in-run, yet
    nothing at generation time told the planner the closed
    method set is required, so the surface had to be REPAIRED
    (one re-plan in run 2) instead of born conformant. When any
    frozen clause is method-surface-flagged, the clauses block
    carries the requirement up front. General: any contract
    family whose clause text pins 405 gets the steering.
    """
    if not any(clause.get("method_surface") for clause in clauses):
        return []
    return [
        "",
        "METHOD SURFACE (the contract pins 405, and the system's "
        "probes check this mechanically): a request handler that "
        "defines only do_GET/do_POST is NON-CONFORMANT — every "
        "other method falls through to the stdlib default 501, "
        "which the contract forbids. A generated handler must "
        "cover the full closed method set (GET, POST, PUT, "
        "DELETE, PATCH, HEAD, OPTIONS): define explicit do_PUT / "
        "do_DELETE / do_PATCH / do_HEAD / do_OPTIONS handlers (or "
        "one dispatch that all of them share), so a method the "
        "route table does not define for a known route answers "
        "with the contract's response for that route — never the "
        "stdlib 501.",
        "HANDLER CONSTRUCTION + DISPATCH (probed): no custom "
        "__init__ (requests serve inside super().__init__()); "
        "read self.server.store; make_server sets server.store; "
        "known path + wrong method = 405, not 404.",
    ]


def format_clauses_block(clauses: list[dict[str, Any]]) -> str:
    """The CONTRACT CLAUSES prompt block: the frozen list + the
    declaration rule, rendered for planner and re-plan prompts."""
    lines = [
        "CONTRACT CLAUSES — the goal-named contract, compiled by the "
        "system into a frozen requirement list. You cannot add, "
        "remove, or rename clauses. EVERY clause below must be "
        "implemented by at least one node and verified by at least "
        "one node: declare coverage on each node with "
        'inputs.clauses = {"implements": ["<clause id>", ...], '
        '"verifies": ["<clause id>", ...]}. A plan that leaves a '
        "clause unimplemented or unverified is rejected, and a run "
        "cannot PASS while a clause is unverified — the system's "
        "own probes check the mechanically checkable clauses "
        "(declared files exist; the HTTP method surface; a declared duplicate error wired to a raise site) outside "
        "your tests.",
    ]
    for clause in clauses:
        lines.append(f"- {clause['id']}: {clause.get('heading')}")
    lines.extend(_method_surface_guidance_lines(clauses))
    lines.extend(_duplicate_error_guidance_lines(clauses))
    lines.extend(_optional_field_guidance_lines(clauses))
    lines.extend(_query_routing_guidance_lines(clauses))
    lines.extend(_health_count_guidance_lines(clauses))
    return "\n".join(lines)


# ── Re-plan (delta) coverage ────────────────────────────────────────
#
# Campaign build #7: the initial planner's coverage rule is a
# full-plan rule — every clause implemented and verified across the
# whole node set. A re-plan is a delta aimed at the clauses the
# brief names as open; judging it by the full rule demands it
# re-declare the whole contract (arm #16: the re-plan died on 24
# full-coverage errors and no v2 ever landed). The delta rule is
# narrower and stricter where it applies:
#
# (a) every emitted node DECLARES its mapping — inputs.clauses is
#     present (empty lists are a declaration; an absent key is
#     not), so no node rides along unaccounted;
# (b) every clause the brief names as failed/uncovered is
#     implemented by at least one node in the delta and verified
#     by at least one (the same declaration semantics as the full
#     rule — the verdict gate and the probes judge the claim);
# (c) declared clause IDs must exist in the frozen list.
#
# Malformed declarations are errors under both rules (the shared
# node_clause_declaration check).


def _node_declares_clauses(node: "PlanNode") -> bool:
    """True when the node carries an inputs.clauses value at all.

    Presence is the delta rule's declaration test: a present dict
    (even with both lists empty) is a declaration; an absent key —
    or an explicit null, which node_clause_declaration also reads
    as absent — is not.
    """
    return (node.inputs or {}).get("clauses") is not None


def _failed_probes_by_clause(
    probe_failures: Any,
) -> dict[str, list[dict[str, Any]]]:
    """Failed probe records grouped by clause ID (build #27).

    The brief's contract_probe_failures channel carries the loop's
    verbatim probe records (clause_id, probe, detail, and — for
    the live runners — flow and the produced file the probe
    exercised). Grouped here so the re-plan prompt and the delta
    rule can name, per clause, the evidence a declaration must
    answer. A record that is not a failure (ok set true) or names
    no clause is ignored — the channel is failures by
    construction, and a stray record must not invent a
    requirement.
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    if not isinstance(probe_failures, (list, tuple)):
        return grouped
    for record in probe_failures:
        if not isinstance(record, dict) or record.get("ok"):
            continue
        clause_id = record.get("clause_id")
        if not isinstance(clause_id, str) or not clause_id:
            continue
        grouped.setdefault(clause_id, []).append(record)
    return grouped


def _probe_names(records: list[dict[str, Any]]) -> str:
    return ", ".join(
        sorted({str(r.get("probe")) for r in records if r.get("probe")})
    )


def _probe_files(records: list[dict[str, Any]]) -> list[str]:
    return sorted(
        {
            str(r["file"])
            for r in records
            if isinstance(r.get("file"), str) and r.get("file")
        }
    )


def _probe_gate_implements_suffix(records: list[dict[str, Any]]) -> str:
    """The probe-gated tail of a delta implements error (build #27).

    Names the failing probes and, when the records carry it, the
    produced file they exercised — for a probe-gated clause the
    declaration requirement is a repair of that file, stated at
    the point of rejection so one repair round can answer it.
    """
    files = _probe_files(records)
    target = ", ".join(files) if files else "the code the probe exercises"
    flows = [
        str(r["flow"])
        for r in records
        if isinstance(r.get("flow"), str) and r.get("flow")
    ]
    probe_text = _probe_names(records)
    if flows:
        probe_text += f"; flow(s): {', '.join(flows)}"
    return (
        f" — this clause is PROBE-GATED: the system's probe(s) "
        f"({probe_text}) against {target} are failing "
        "(see the brief's contract probe failures); declare it in "
        f'the "implements" list of a node that repairs {target} — '
        'a "verifies" declaration does not implement a probe-gated '
        "clause, and the clause verifies only when the probe passes "
        "on the repaired tree"
    )


def _probe_gate_verifies_suffix(records: list[dict[str, Any]]) -> str:
    """The probe-gated tail of a delta verifies error (build #27)."""
    return (
        f" — this clause is PROBE-GATED: the system's probe(s) "
        f"({_probe_names(records)}) judge it, so a node's tests do "
        "not verify it; it verifies when the probe passes on the "
        'repaired tree — declare "verifies" on the node that '
        "re-checks the repair"
    )


def _is_test_path_cc(path: str) -> bool:
    """True when a written path names a test file (judge's rule)."""
    parts = [p for p in str(path).replace("\\", "/").split("/") if p]
    if not parts:
        return False
    base = parts[-1]
    return (
        base.startswith("test_")
        or base.endswith("_test.py")
        or "tests" in parts[:-1]
    )


def _node_impl_write_paths(node: "PlanNode") -> list[str]:
    """The non-test paths a delta node writes (F3 repair evidence).

    The memory layer's write targets (write-claw targets and shell
    writes it can prove), plus an edit-form node's declared target:
    a node carrying "edits" or "content" against a file_path/path
    writes that file by construction (the scoped-edit form the
    run-4 delta used). Test paths never count — a test-file edit is
    not an implementation repair (the #155 principle).
    """
    from .memory import write_targets_for_node

    paths = set(write_targets_for_node(node))
    inputs = node.inputs or {}
    target = inputs.get("file_path") or inputs.get("path")
    if (
        isinstance(target, str)
        and target
        and ("content" in inputs or "edits" in inputs)
    ):
        paths.add(target)
    return sorted(p for p in paths if not _is_test_path_cc(p))


def co_attributed_clause_groups(
    clause_facts: Any,
    clause_ids: Any = None,
) -> list[frozenset]:
    """BACKLOG #160 (F3): co-attribution groups among clauses.

    Two clauses are co-attributed when the system facts recorded
    for the failed plan version (the brief's clause_system_facts)
    give them the IDENTICAL verify-node set and implementer-node
    sets sharing at least one node: one implementation surface,
    judged by one verifier set, opened by the same verification
    failure. Verification run 4 at 5d2ec08 is the shape: C08/C09/C10
    carried verify {node-7, node-9} and implementers {node-3} /
    {node-3, node-5} / {node-3} — three headings over one file —
    and the delta rule rejected a one-clause repair for not
    declaring all three. The grouping keys ONLY on the recorded
    node sets, never on clause numbers or file names. A clause
    joins a group only when its own implementation passed and no
    probe failed it: a clause whose implementation is itself at
    fault is never waived into a sibling's repair. Groups are the
    connected components of the relation, of size >= 2, optionally
    restricted to ``clause_ids``.
    """
    if not isinstance(clause_facts, dict):
        return []
    wanted = (
        {str(c) for c in clause_ids} if clause_ids is not None else None
    )
    eligible: dict[str, tuple[frozenset, frozenset]] = {}
    for clause_id, fact in clause_facts.items():
        if not isinstance(fact, dict):
            continue
        cid = str(clause_id)
        if wanted is not None and cid not in wanted:
            continue
        if not fact.get("implement_passed") or fact.get("probe_failed"):
            continue
        implement = frozenset(
            str(n) for n in fact.get("implement_nodes") or []
        )
        verify = frozenset(str(n) for n in fact.get("verify_nodes") or [])
        if not implement or not verify:
            continue
        eligible[cid] = (implement, verify)
    parent: dict[str, str] = {cid: cid for cid in eligible}

    def _find(cid: str) -> str:
        while parent[cid] != cid:
            parent[cid] = parent[parent[cid]]
            cid = parent[cid]
        return cid

    ids = sorted(eligible)
    for i, left in enumerate(ids):
        for right in ids[i + 1 :]:
            left_impl, left_verify = eligible[left]
            right_impl, right_verify = eligible[right]
            if left_verify == right_verify and left_impl & right_impl:
                parent[_find(left)] = _find(right)
    groups: dict[str, set[str]] = {}
    for cid in ids:
        groups.setdefault(_find(cid), set()).add(cid)
    return [
        frozenset(members)
        for members in groups.values()
        if len(members) >= 2
    ]


def _group_covered_clause_ids(
    nodes: list["PlanNode"],
    clause_facts: Any,
    clause_ids: Any,
) -> set[str]:
    """Clauses covered-by-group under the F3 rule.

    A group is covered when some delta node declares "implements"
    for at least one member clause AND that node writes a non-test
    (implementation) file — the delta's edit touches the shared
    implementation surface, so every member is repaired-and-
    reverified through the group's shared verify nodes. Returns
    the covered member ids (empty without facts or a qualifying
    implementing node).
    """
    groups = co_attributed_clause_groups(clause_facts, clause_ids)
    if not groups:
        return set()
    covered: set[str] = set()
    for group in groups:
        for node in nodes:
            implements, _verifies, error = node_clause_declaration(node)
            if error is not None or not (set(implements) & group):
                continue
            if _node_impl_write_paths(node):
                covered |= group
                break
    return covered


def clause_delta_errors(
    nodes: list["PlanNode"],
    clauses: list[dict[str, Any]],
    required_ids: Any,
    probe_failures: Any = None,
    verify_only_ids: Any = None,
    clause_facts: Any = None,
) -> list[str]:
    """Plan errors for the re-plan delta coverage rule (build #7).

    ``required_ids`` is the brief's open-clause set (the judge's
    uncovered clauses plus the probe-failed clauses), intersected
    with the frozen list — an ID the frozen list does not carry
    cannot be required of the delta. Runs under the same authored
    gating as the full rule, in its place, when the caller marks
    the parse as a re-plan delta.

    ``probe_failures`` (campaign build #27) is the brief's verbatim
    probe-failure records; when a required clause carries failed
    records, its coverage errors name the probe and the file a
    repair must target (see _probe_gate_implements_suffix). The
    rule itself is unchanged — the records only make the error
    answerable. Without them the errors are byte-identical to
    before.

    ``clause_facts`` (BACKLOG #160, F3) is the brief's
    clause_system_facts: when supplied, co-attributed required
    clauses are covered as a group (see the group_covered block
    below). Without it the group rule is inert.
    """
    errors: list[str] = []
    known = {str(clause["id"]) for clause in clauses}
    headings = {str(clause["id"]): clause.get("heading") for clause in clauses}
    required = [
        str(clause["id"])
        for clause in clauses
        if str(clause["id"]) in set(required_ids or ())
    ]
    for node in nodes:
        implements, verifies, error = node_clause_declaration(node)
        if error is not None:
            errors.append(error)
            continue
        if not _node_declares_clauses(node):
            errors.append(
                f"node '{node.id}' declares no contract-clause "
                "mapping — every node in a re-plan must declare "
                'inputs.clauses = {"implements": [...], "verifies": '
                "[...]} (empty lists are a declaration that the node "
                "covers nothing; an absent mapping is not)"
            )
            continue
        for clause_id in implements + verifies:
            if clause_id not in known:
                errors.append(
                    _unknown_clause_id_error(node.id, clause_id, clauses)
                )
    coverage = coverage_map(nodes)
    delta_nodes_by_id = {node.id: node for node in nodes}
    clauses_by_id = {str(c["id"]): c for c in clauses}
    probe_by_clause = _failed_probes_by_clause(probe_failures)
    verify_only = set(verify_only_ids or ())
    # BACKLOG #160 (F3): co-attributed clauses (identical recorded
    # verify-node set, sharing an implementer — see
    # co_attributed_clause_groups) are covered as a group: when a
    # delta node implements one member with an implementation-file
    # write, the members it does not name are covered-by-repair and
    # owe no separate "implements" declaration. Their "verifies"
    # obligation is unchanged — the group still has to be
    # re-verified. Without clause_facts (every caller before #160)
    # the set is empty and the errors are byte-identical to before.
    group_covered = _group_covered_clause_ids(nodes, clause_facts, required)
    for clause_id in required:
        entry = coverage.get(clause_id) or {"implement": [], "verify": []}
        records = probe_by_clause.get(clause_id) or []
        if clause_id in verify_only:
            # BACKLOG #124B: a clause unverified solely because its
            # verification node timed out / never ran is a
            # verify-only obligation -- a node that re-runs the
            # verification satisfies it; no "implements" declaration
            # is demanded for code that already implements it.
            if not entry["verify"]:
                errors.append(
                    f"open contract clause {clause_id} "
                    f"({headings.get(clause_id)}) is verify-only in "
                    "this re-plan (its verification node timed out "
                    "or never ran) -- declare it in the \"verifies\" "
                    "list of the node that re-runs its verification "
                    "(inputs.clauses); no \"implements\" declaration "
                    "is required for it"
                )
            continue
        if not entry["implement"] and clause_id not in group_covered:
            message = (
                f"open contract clause {clause_id} "
                f"({headings.get(clause_id)}) is not implemented by "
                "any node in this re-plan — the brief names it as "
                "still open; declare it in the \"implements\" list of "
                "the node that repairs it (inputs.clauses)"
            )
            if records:
                message += _probe_gate_implements_suffix(records)
            errors.append(message)
        if not entry["verify"]:
            message = (
                f"open contract clause {clause_id} "
                f"({headings.get(clause_id)}) is not verified by "
                "any node in this re-plan — declare it in the "
                '"verifies" list of the node whose tests or checks '
                "prove it (inputs.clauses); the system's own probes "
                "independently check the mechanically checkable "
                "clauses"
            )
            if records:
                message += _probe_gate_verifies_suffix(records)
            errors.append(message)
        elif entry["verify"] and not _clause_has_probes(
            clauses_by_id.get(clause_id) or {}
        ) and all(
            _node_is_presence_only(delta_nodes_by_id[nid])
            for nid in entry["verify"]
            if nid in delta_nodes_by_id
        ):
            # BACKLOG #113 Fix B, delta form: same #96 mirror as
            # clause_coverage_errors — a presence-only verifier
            # does not verify a probe-less open clause.
            errors.append(
                f"open contract clause {clause_id} "
                f"({headings.get(clause_id)}) is verified only by "
                "presence-only node(s) "
                f"({', '.join(entry['verify'])}): a node whose "
                "criteria are all file_exists/file_matches proves "
                "the artifact exists, not the behaviour, and this "
                "clause has no system probe — declare it in the "
                '"verifies" list of the node that runs the tests '
                "or checks that prove it (inputs.clauses)"
            )
    return errors


def delta_clause_coverage(
    nodes: list["PlanNode"],
    clauses: list[dict[str, Any]],
    clause_facts: Any = None,
) -> dict[str, list[str]]:
    """The clauses a re-plan delta declares it addresses.

    {"implements": [...], "verifies": [...], "addressed": [...]}
    — frozen-list IDs only, in frozen-list order. Recorded into
    the brief by replan_from_brief and stamped by the loop into
    the new plan version's metadata (build #7), so the delta's
    coverage claim is part of the run record the verdict gate's
    per-version accounting is checked against.

    BACKLOG #160 (F3): when the brief's clause_system_facts are
    supplied, co-attributed group members covered by the group
    rule (see _group_covered_clause_ids) count as implemented —
    the stamped coverage must agree with what clause_delta_errors
    accepted, or the run record would claim less than the delta
    was judged to cover.
    """
    coverage = coverage_map(nodes)
    group_covered = _group_covered_clause_ids(
        nodes, clause_facts, [str(c["id"]) for c in clauses]
    )
    implements: list[str] = []
    verifies: list[str] = []
    for clause in clauses:
        clause_id = str(clause["id"])
        entry = coverage.get(clause_id)
        if entry and entry["implement"]:
            implements.append(clause_id)
        elif clause_id in group_covered:
            implements.append(clause_id)
        if entry and entry["verify"]:
            verifies.append(clause_id)
    return {
        "implements": implements,
        "verifies": verifies,
        "addressed": sorted(set(implements) | set(verifies)),
    }


def _probe_gated_guidance_lines(
    clauses: list[dict[str, Any]],
    required_ids: Any,
    probe_failures: Any,
) -> list[str]:
    """Generation steering for probe-gated open clauses (build #27).

    Arm #35: the brief carried the store probes' failures verbatim
    and the delta rule demanded the clauses, yet three re-plan
    attempts never declared them implemented — the prompt nowhere
    said what a probe-gated clause requires. A clause the system's
    probes judge is not verified by any node's tests, and it is
    not implemented by a declaration on a reading or test node:
    the delta must carry a node that repairs the file the probe
    exercised (the probe records name it) and declares the clause
    in that node's "implements" list. Rendered only for open
    clauses with failed probe records in the brief; a brief
    without them renders byte-identically to before.
    """
    grouped = _failed_probes_by_clause(probe_failures)
    if not grouped:
        return []
    required = {
        str(clause["id"])
        for clause in clauses
        if str(clause["id"]) in set(required_ids or ())
    }
    lines: list[str] = []
    for clause in clauses:
        clause_id = str(clause["id"])
        records = grouped.get(clause_id) or []
        if not records or clause_id not in required:
            continue
        if not lines:
            lines.append("")
            lines.append(
                "PROBE-GATED open clauses (the system's deterministic "
                "probes judge these clauses — no node's tests verify "
                "them, and they verify only when the probe passes on "
                "the repaired tree):"
            )
        detail = f"probe(s): {_probe_names(records)}"
        flows = [
            str(r["flow"])
            for r in records
            if isinstance(r.get("flow"), str) and r.get("flow")
        ]
        if flows:
            detail += f"; failing flow(s): {', '.join(flows)}"
        files = _probe_files(records)
        if files:
            target = ", ".join(files)
            detail += f"; exercised file: {target}"
            lines.append(
                f"- {clause_id} ({clause.get('heading')}): {detail}. "
                f"Your delta must include a node that repairs {target} "
                "and declares this clause in that node's "
                '\"implements\" list; declare \"verifies\" on the '
                "node that re-checks the repair."
            )
        else:
            lines.append(
                f"- {clause_id} ({clause.get('heading')}): {detail}. "
                "Your delta must include a node that repairs the code "
                "the probe exercises and declares this clause in the "
                '\"implements\" list of that node; declare '
                '\"verifies\" on the node that re-checks the repair.'
            )
    return lines


def format_replan_clauses_block(
    clauses: list[dict[str, Any]],
    required_ids: Any,
    probe_failures: Any = None,
    verify_only_ids: Any = None,
) -> str:
    """The CONTRACT CLAUSES block for a re-plan prompt (build #7).

    The frozen list, the delta declaration rule, and the brief's
    open clauses as the delta's assigned targets. Unlike the
    initial planner's block, full-plan coverage is NOT demanded:
    clauses the brief does not name as open keep the standing the
    current plan version gave them, and the verdict gate
    re-derives every clause's state from the new version's nodes —
    a clause whose declarations this delta drops re-opens in the
    next brief rather than passing silently.
    """
    required = [
        clause
        for clause in clauses
        if str(clause["id"]) in set(required_ids or ())
    ]
    lines = [
        "CONTRACT CLAUSES (re-plan) — the goal-named contract, "
        "compiled by the system into a frozen requirement list. "
        "You cannot add, remove, or rename clauses. This is a "
        "delta plan, judged by the delta rule:",
        "- EVERY node you emit must declare its clause mapping: "
        'inputs.clauses = {"implements": ["<clause id>", ...], '
        '"verifies": ["<clause id>", ...]}. A node with no '
        "inputs.clauses key is rejected; empty lists are allowed "
        "for a node that genuinely implements and verifies "
        "nothing.",
        "- Each OPEN clause below must be implemented by at least "
        "one node in this delta and verified by at least one node "
        "in this delta. Declare \"verifies\" on the node whose "
        "tests or checks prove the clause — the system's own "
        "probes independently check the mechanically checkable "
        "clauses (declared files exist; the HTTP method surface; "
        "the live request flows), so a declaration is a claim the "
        "probes and the run will judge.",
        "- Clauses NOT listed as open need no coverage in this "
        "delta.",
        "",
        "Frozen clause list:",
    ]
    for clause in clauses:
        lines.append(f"- {clause['id']}: {clause.get('heading')}")
    lines.append("")
    if required:
        lines.append("OPEN clauses this re-plan must address:")
        for clause in required:
            lines.append(f"- {clause['id']}: {clause.get('heading')}")
    else:
        lines.append(
            "OPEN clauses this re-plan must address: none named by "
            "the brief — the per-node declaration rule above still "
            "applies to every node."
        )
    if verify_only_ids:
        lines.append("")
        lines.append(
            "VERIFY-ONLY open clauses (unverified solely because "
            "their verification node timed out or never ran -- the "
            "standing code already implements them): "
            + ", ".join(str(c) for c in verify_only_ids)
            + ". For these, declare only \"verifies\" on the node "
            "that re-runs the verification; do NOT declare or "
            "attempt a re-implementation."
        )
    lines.extend(
        _probe_gated_guidance_lines(clauses, required_ids, probe_failures)
    )
    lines.extend(_method_surface_guidance_lines(clauses))
    lines.extend(_duplicate_error_guidance_lines(clauses))
    lines.extend(_optional_field_guidance_lines(clauses))
    lines.extend(_query_routing_guidance_lines(clauses))
    lines.extend(_health_count_guidance_lines(clauses))
    return "\n".join(lines)


# ── Deterministic probes ────────────────────────────────────────────


def _handler_surface_ok(root: Path, spec_path: str) -> tuple[bool, str]:
    """True when the spec package's handler surface is deliberate.

    Scans the spec's directory for classes subclassing a
    *RequestHandler base. The surface is deliberate when some
    handler defines a method handler beyond do_GET/do_POST, a
    __getattr__ fallback, or a handle_one_request override — any
    of these means non-GET/POST methods get defined behavior
    instead of the stdlib's default 501.
    """
    spec_dir = root / PurePosixPath(spec_path).parent.as_posix()
    if not spec_dir.is_dir():
        return False, f"package directory {spec_dir} does not exist"
    handler_found = False
    for path in sorted(spec_dir.glob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError, ValueError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef):
                continue
            base_names = set()
            for base in node.bases:
                if isinstance(base, ast.Name):
                    base_names.add(base.id)
                elif isinstance(base, ast.Attribute):
                    base_names.add(base.attr)
            if not any(name.endswith("RequestHandler") for name in base_names):
                continue
            handler_found = True
            methods = {
                stmt.name
                for stmt in node.body
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            if (
                methods & set(_EXTRA_METHOD_HANDLERS)
                or "__getattr__" in methods
                or "handle_one_request" in methods
            ):
                return True, (
                    f"{path.name}:{node.name} defines method handling "
                    "beyond do_GET/do_POST"
                )
    if handler_found:
        return False, (
            "request handler class(es) define only do_GET/do_POST — "
            "every other method falls through to the stdlib 501 "
            "default the contract forbids"
        )
    return False, "no request handler class found in the package"


def generated_test_safety_gaps(content: str) -> list[str]:
    """Deadlock / hang patterns in generated test source (#124A).

    Returns human-readable problems: (1) a ``shutdown()`` call on a
    server whose ``serve_forever`` loop was never started in a
    thread -- ``BaseServer.shutdown()`` blocks until that loop sets
    its event, so the test deadlocks until the node timeout; use
    ``server_close()`` alone for a never-served server; (2) a
    ``urlopen(...)`` call with no ``timeout=`` -- a wedged handler
    then hangs the verification node instead of failing fast.
    Unparseable content reports no gaps (syntax is other
    validators domain). A threaded serve_forever (Thread target /
    argument referencing serve_forever) is the pass pattern.
    """
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return []
    # BACKLOG #146 (Bundle 3, diagnosis #145 run 3): a generated test
    # whose helper unconditionally json-parses a response body breaks
    # on HEAD responses — http.client treats HEAD as bodyless no
    # matter what the server writes, so json.loads on the (empty)
    # body raises JSONDecodeError before any assertion runs, and no
    # server-side change can ever pass it. Flag it when the file
    # issues a HEAD request (a "HEAD" literal or a do_HEAD / head
    # test name) AND some function json-parses a .read() result —
    # directly, or via a variable assigned from a .read() call —
    # with no emptiness guard (an If / conditional expression
    # mentioning that variable or the parse in the same function).
    head_problems: list[str] = []
    head_present = any(
        isinstance(node, ast.Constant) and node.value == "HEAD"
        for node in ast.walk(tree)
    ) or any(
        isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        and "head" in node.name.lower()
        for node in ast.walk(tree)
    )
    if head_present:
        for func in ast.walk(tree):
            if not isinstance(func, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            read_vars: set[str] = set()
            for node in ast.walk(func):
                if (
                    isinstance(node, ast.Assign)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Attribute)
                    and node.value.func.attr == "read"
                ):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            read_vars.add(target.id)
            # A guard counts only when it actually conditions the
            # parse: a json.loads inside a conditional expression,
            # or an If whose TEST mentions a read variable (the
            # emptiness check). An unrelated If in the same helper
            # (the run-3 helper's `if body is not None:` request
            # branch) is NOT a guard — that distinction is the
            # whole run-3 lesson.
            loads_in_ifexp: set[int] = set()
            for node in ast.walk(func):
                if isinstance(node, ast.IfExp):
                    for sub in ast.walk(node):
                        loads_in_ifexp.add(id(sub))
            if_tests = [
                node.test for node in ast.walk(func) if isinstance(node, ast.If)
            ]
            for node in ast.walk(func):
                if not (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "loads"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == "json"
                    and node.args
                ):
                    continue
                arg = node.args[0]
                # Unwrap a .decode("utf-8") / .encode(...) call: the
                # generated helpers parse read().decode(...) as often
                # as they parse read() directly.
                inner = arg
                if (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr in ("decode", "encode")
                ):
                    inner = inner.func.value
                direct_read = (
                    isinstance(inner, ast.Call)
                    and isinstance(inner.func, ast.Attribute)
                    and inner.func.attr == "read"
                )
                via_read_var = isinstance(inner, ast.Name) and inner.id in read_vars
                guarded = id(node) in loads_in_ifexp or (
                    via_read_var
                    and any(
                        isinstance(sub, ast.Name) and sub.id == inner.id
                        for test in if_tests
                        for sub in ast.walk(test)
                    )
                )
                if (direct_read or via_read_var) and not guarded:
                    head_problems.append(
                        "a test helper json-parses a response body "
                        "unconditionally, but this file issues HEAD "
                        "requests: a HEAD response has no body by HTTP "
                        "semantics (http.client returns an empty body "
                        "regardless of what the server writes), so "
                        "json.loads raises JSONDecodeError before any "
                        "assertion runs and NO server change can pass "
                        "the test — tolerate an empty body for HEAD "
                        "(parse only when the body is non-empty)"
                    )
    threaded_serve = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name == "Thread":
                for sub in ast.walk(node):
                    if isinstance(sub, ast.Attribute) and sub.attr == "serve_forever":
                        threaded_serve = True
    problems: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        is_urlopen = (isinstance(func, ast.Attribute) and func.attr == "urlopen") or (isinstance(func, ast.Name) and func.id == "urlopen")
        if isinstance(func, ast.Attribute) and func.attr == "shutdown":
            if not threaded_serve:
                problems.append(
                    "shutdown() is called on a server whose serve_forever "
                    "loop is never started in a thread -- shutdown() blocks "
                    "forever waiting for that loop; call server_close() "
                    "alone, or start serve_forever in a thread first"
                )
        if is_urlopen:
            keywords = {kw.arg for kw in node.keywords}
            if "timeout" not in keywords and None not in keywords:
                problems.append(
                    "urlopen() is called without timeout= -- a wedged "
                    "handler hangs the test until the node timeout; "
                    "pass an explicit timeout (for example timeout=5)"
                )
    problems.extend(head_problems)
    return problems


def handler_surface_gaps(content: str) -> list[tuple[str, list[str]]]:
    """Per-class method-surface gaps in one file's source text.

    Returns (class name, missing handlers) for every class in the
    file that resolves to a request handler — a base name ending
    in "RequestHandler", with the file's own class definitions
    resolved through the chain — whose effective method set lacks
    part of the closed extra-method set (_EXTRA_METHOD_HANDLERS).
    A class whose chain defines __getattr__ or handle_one_request
    answers every method deliberately and has no gap; unparseable
    content has none either (syntax belongs to other validators).

    The gap condition is _handler_surface_ok's own failure
    condition, per class: a handler defining NONE of the extra
    handlers leaves every non-GET/POST method to the stdlib 501
    default — that is the ship build #26 gates (held-out A's
    failing runs shipped exactly a do_GET/do_POST-only handler).
    A handler defining SOME extra handler has a deliberate
    surface by the contract's own static judgment; finer
    per-method behavior is the live method matrix's domain
    (execution-time, route-aware), and a planning gate stricter
    than the contract's probe would decline content the probe
    accepts. So the missing set reported for a gapped class is
    the full extra set, and a deliberate class reports no gap.
    """
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return []
    classes = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    }
    if not classes:
        return []

    def _base_names(class_node: ast.ClassDef) -> list[str]:
        names: list[str] = []
        for base in class_node.bases:
            if isinstance(base, ast.Name):
                names.append(base.id)
            elif isinstance(base, ast.Attribute):
                names.append(base.attr)
        return names

    def _own_methods(class_node: ast.ClassDef) -> set[str]:
        return {
            stmt.name
            for stmt in class_node.body
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
        }

    def _is_handler(class_node: ast.ClassDef, seen: frozenset) -> bool:
        for name in _base_names(class_node):
            if name.endswith("RequestHandler"):
                return True
            parent = classes.get(name)
            if parent is not None and name not in seen:
                if _is_handler(parent, seen | {name}):
                    return True
        return False

    def _effective_methods(
        class_node: ast.ClassDef, seen: frozenset
    ) -> set[str]:
        methods = _own_methods(class_node)
        for name in _base_names(class_node):
            parent = classes.get(name)
            if parent is not None and name not in seen:
                methods |= _effective_methods(parent, seen | {name})
        return methods

    gaps: list[tuple[str, list[str]]] = []
    for name, class_node in classes.items():
        if not _is_handler(class_node, frozenset({name})):
            continue
        methods = _effective_methods(class_node, frozenset({name}))
        if "__getattr__" in methods or "handle_one_request" in methods:
            continue
        if methods & set(_EXTRA_METHOD_HANDLERS):
            continue  # a deliberate surface (see the docstring)
        missing = [m for m in _EXTRA_METHOD_HANDLERS if m not in methods]
        if missing:
            gaps.append((name, missing))
    return gaps


# ── Handler construction + cross-method dispatch (BACKLOG #116) ──
#
# Task C at 57c7643 (#115 diagnosis): all four runs' v1 servers
# broke the handler↔store binding, and the local-repair seam
# re-broke it the same way — the seam's acceptance check was
# file_exists only, so an equally broken repair was accepted.
# The binding is fragile for a structural reason:
# BaseHTTPRequestHandler.__init__ serves the request *inside*
# super().__init__(), so any store capture that runs before
# super() sees no self.server, and any that runs after it is too
# late for the request being served. The decidable signatures:
#   * kwargs.pop("store") in a handler __init__ — make_server
#     never passes a store kwarg (the handler is constructed by
#     the server, not by make_server): KeyError on every request,
#     or None with the defaulted form;
#   * a read of self.server before the super().__init__() call —
#     the attribute does not exist yet: AttributeError;
#   * self.<store attr> assigned None in __init__ and never bound
#     from anywhere else;
#   * handler methods reading a channel make_server never binds
#     (it binds server.<attr>, or a class attribute via type(...),
#     while the methods read the other one).
# The canonical pattern — no custom __init__, methods read
# self.server.store, make_server assigns server.store = store —
# reports no gaps, as does the class-attribute pattern (methods
# read self.<attr>, the class or a type(...) binding provides it).


def _class_base_names(class_node: ast.ClassDef) -> list[str]:
    names: list[str] = []
    for base in class_node.bases:
        if isinstance(base, ast.Name):
            names.append(base.id)
        elif isinstance(base, ast.Attribute):
            names.append(base.attr)
    return names


def _is_handler_class(
    classes: dict[str, ast.ClassDef], class_node: ast.ClassDef, seen: frozenset
) -> bool:
    for name in _class_base_names(class_node):
        if name.endswith("RequestHandler"):
            return True
        parent = classes.get(name)
        if parent is not None and name not in seen:
            if _is_handler_class(classes, parent, seen | {name}):
                return True
    return False


def _effective_methods(
    classes: dict[str, ast.ClassDef], class_node: ast.ClassDef, seen: frozenset
) -> dict[str, ast.FunctionDef | ast.AsyncFunctionDef]:
    methods: dict[str, ast.FunctionDef | ast.AsyncFunctionDef] = {}
    for name in _class_base_names(class_node):
        parent = classes.get(name)
        if parent is not None and name not in seen:
            methods.update(_effective_methods(classes, parent, seen | {name}))
    for stmt in class_node.body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            methods[stmt.name] = stmt
    return methods


def _subclass_bindings(
    classes: dict[str, ast.ClassDef], call: ast.Call
) -> set[tuple[str, str]]:
    """Bindings from a same-module class constructed by make_server.

    Walks the class __init__ for ``self.<attr> = <param>`` (also
    AnnAssign / setattr(self, ...) forms) where <param> is an
    __init__ parameter make_server actually supplies, positionally
    or by keyword. A param that is never supplied does not bind.
    """
    if isinstance(call.func, ast.Name):
        cls_name = call.func.id
    elif isinstance(call.func, ast.Attribute):
        cls_name = call.func.attr
    else:
        return set()
    class_node = classes.get(cls_name)
    if class_node is None:
        return set()
    methods = _effective_methods(classes, class_node, frozenset({cls_name}))
    init = methods.get("__init__")
    if init is None:
        return set()
    params = [a.arg for a in (*init.args.posonlyargs, *init.args.args)]
    if params and params[0] == "self":
        params = params[1:]
    supplied: set[str] = set()
    if any(isinstance(arg, ast.Starred) for arg in call.args):
        supplied.update(params)
    else:
        supplied.update(params[: len(call.args)])
    for kw in call.keywords:
        if kw.arg is None:
            supplied.update(params)
            supplied.update(a.arg for a in init.args.kwonlyargs)
        else:
            supplied.add(kw.arg)
    out: set[tuple[str, str]] = set()
    for sub in ast.walk(init):
        if isinstance(sub, ast.Assign) and isinstance(sub.value, ast.Name):
            if sub.value.id not in supplied:
                continue
            for target in sub.targets:
                if (
                    isinstance(target, ast.Attribute)
                    and isinstance(target.value, ast.Name)
                    and target.value.id == "self"
                ):
                    out.add(("server", target.attr))
        elif isinstance(sub, ast.AnnAssign) and isinstance(sub.value, ast.Name):
            if sub.value.id in supplied and (
                isinstance(sub.target, ast.Attribute)
                and isinstance(sub.target.value, ast.Name)
                and sub.target.value.id == "self"
            ):
                out.add(("server", sub.target.attr))
        elif (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Name)
            and sub.func.id == "setattr"
            and len(sub.args) >= 3
            and isinstance(sub.args[0], ast.Name)
            and sub.args[0].id == "self"
            and isinstance(sub.args[1], ast.Constant)
            and isinstance(sub.args[1].value, str)
            and isinstance(sub.args[2], ast.Name)
            and sub.args[2].id in supplied
        ):
            out.add(("server", sub.args[1].value))
    return out


def _make_server_bindings(tree: ast.Module) -> set[tuple[str, str]] | None:
    """The store channels make_server binds, or None if absent.

    ("server", attr) for ``server.<attr> = ...`` assignments,
    ("class", key) for ``type("Bound", ..., {"key": ...})``
    class-attribute bindings, and ("server", attr) for a
    same-module server subclass whose __init__ binds
    ``self.<attr>`` from a parameter make_server supplies when
    it constructs that subclass (the Task B baseline pattern).
    """
    bindings: set[tuple[str, str]] = set()
    found = False
    classes = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    }
    for node in ast.walk(tree):
        if not (isinstance(node, ast.FunctionDef) and node.name == "make_server"):
            continue
        found = True
        for sub in ast.walk(node):
            if isinstance(sub, ast.Assign):
                for target in sub.targets:
                    if isinstance(target, ast.Attribute):
                        bindings.add(("server", target.attr))
            if isinstance(sub, ast.Call):
                if (
                    isinstance(sub.func, ast.Name)
                    and sub.func.id == "setattr"
                    and len(sub.args) >= 2
                    and isinstance(sub.args[1], ast.Constant)
                    and isinstance(sub.args[1].value, str)
                ):
                    bindings.add(("server", sub.args[1].value))
                bindings.update(_subclass_bindings(classes, sub))
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Name)
                and sub.func.id == "type"
            ):
                for arg in sub.args:
                    if isinstance(arg, ast.Dict):
                        for key in arg.keys:
                            if isinstance(key, ast.Constant) and isinstance(
                                key.value, str
                            ):
                                bindings.add(("class", key.value))
    return bindings if found else None


def handler_construction_gaps(content: str) -> list[tuple[str, list[str]]]:
    """Per-class handler-construction defects in one file's source.

    Returns (class name, problems) for every request-handler
    class whose store binding follows one of the broken patterns
    in the section comment above. Unparseable content and the
    canonical patterns report no gaps.
    """
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return []
    classes = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    }
    if not classes:
        return []
    bindings = _make_server_bindings(tree)
    gaps: list[tuple[str, list[str]]] = []
    for name, class_node in classes.items():
        if not _is_handler_class(classes, class_node, frozenset({name})):
            continue
        problems: list[str] = []
        methods = _effective_methods(classes, class_node, frozenset({name}))
        class_attrs = {
            target.id
            for stmt in class_node.body
            if isinstance(stmt, ast.Assign)
            for target in stmt.targets
            if isinstance(target, ast.Name)
        }
        init = methods.get("__init__")
        init_store_attrs: set[str] = set()
        if init is not None:
            super_index = len(init.body)
            for idx, stmt in enumerate(init.body):
                if any(
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "__init__"
                    and isinstance(sub.func.value, ast.Call)
                    and isinstance(sub.func.value.func, ast.Name)
                    and sub.func.value.func.id == "super"
                    for sub in ast.walk(stmt)
                ):
                    super_index = idx
                    break
            for sub in ast.walk(init):
                if (
                    isinstance(sub, ast.Call)
                    and isinstance(sub.func, ast.Attribute)
                    and sub.func.attr == "pop"
                    and isinstance(sub.func.value, ast.Name)
                    and sub.func.value.id == "kwargs"
                    and sub.args
                    and isinstance(sub.args[0], ast.Constant)
                    and sub.args[0].value == "store"
                ):
                    defaulted = len(sub.args) > 1 or bool(sub.keywords)
                    problems.append(
                        "handler __init__ captures the store via "
                        "kwargs.pop('store'"
                        + (", None)" if defaulted else ")")
                        + " — make_server never passes a store kwarg "
                        "(the server constructs the handler), so the "
                        "store is "
                        + ("None" if defaulted else "a KeyError")
                        + " on every request"
                    )
                if isinstance(sub, ast.Attribute) and isinstance(
                    sub.value, ast.Name
                ) and sub.value.id == "self":
                    init_store_attrs.add(sub.attr)
            for stmt in init.body[:super_index]:
                if any(
                    isinstance(sub, ast.Attribute)
                    and isinstance(sub.value, ast.Name)
                    and sub.value.id == "self"
                    and sub.attr == "server"
                    for sub in ast.walk(stmt)
                ):
                    problems.append(
                        "handler __init__ reads self.server before "
                        "super().__init__() — the attribute does not "
                        "exist yet (AttributeError on every request)"
                    )
                    break
            none_attrs = {
                target.attr
                for sub in ast.walk(init)
                if isinstance(sub, ast.Assign)
                and isinstance(sub.value, ast.Constant)
                and sub.value.value is None
                for target in sub.targets
                if isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
                and "store" in target.attr
            }
            bound_attrs = {
                target.attr
                for sub in ast.walk(init)
                if isinstance(sub, ast.Assign)
                and not (
                    isinstance(sub.value, ast.Constant) and sub.value.value is None
                )
                for target in sub.targets
                if isinstance(target, ast.Attribute)
                and isinstance(target.value, ast.Name)
                and target.value.id == "self"
            }
            for attr in sorted(none_attrs - bound_attrs):
                problems.append(
                    f"handler __init__ assigns self.{attr} = None and "
                    "never binds it from the server — every "
                    "store-backed route raises AttributeError"
                )
        read_store_attrs: set[str] = set()
        server_read_attrs: set[str] = set()
        for method_name, method in methods.items():
            if method_name == "__init__":
                continue
            for sub in ast.walk(method):
                if not isinstance(sub, ast.Attribute):
                    continue
                if (
                    isinstance(sub.value, ast.Attribute)
                    and isinstance(sub.value.value, ast.Name)
                    and sub.value.value.id == "self"
                    and sub.value.attr == "server"
                ):
                    server_read_attrs.add(sub.attr)
                elif (
                    isinstance(sub.value, ast.Name)
                    and sub.value.id == "self"
                    and "store" in sub.attr
                ):
                    read_store_attrs.add(sub.attr)
        for attr in sorted(read_store_attrs):
            if attr in class_attrs:
                continue  # the class-attribute channel works
            if attr in init_store_attrs and not any(
                attr in problem for problem in problems
            ):
                problems.append(
                    f"handler methods read self.{attr}, which is "
                    "captured only in __init__ — the request is "
                    "served inside super().__init__(), so the "
                    "capture is missing or too late; read "
                    "self.server.store instead (no custom __init__)"
                )
        if bindings is not None:
            for attr in sorted(server_read_attrs):
                if ("server", attr) not in bindings:
                    problems.append(
                        f"handler methods read self.server.{attr} but "
                        f"make_server never binds it (it binds "
                        f"{sorted(bindings) or 'nothing'}) — the "
                        "binding channel and the read channel differ"
                    )
        if problems:
            gaps.append((name, problems))
    return gaps


def _dispatch_served_paths(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Path literals one dispatch method serves.

    Literals compared against the request path, plus startswith
    prefixes, normalized without a trailing slash.
    """
    paths: set[str] = set()
    for sub in ast.walk(func):
        if isinstance(sub, ast.Compare):
            for operand in [sub.left, *sub.comparators]:
                if (
                    isinstance(operand, ast.Constant)
                    and isinstance(operand.value, str)
                    and operand.value.startswith("/")
                ):
                    paths.add(operand.value.rstrip("/") or "/")
        if (
            isinstance(sub, ast.Call)
            and isinstance(sub.func, ast.Attribute)
            and sub.func.attr == "startswith"
            and sub.args
            and isinstance(sub.args[0], ast.Constant)
            and isinstance(sub.args[0].value, str)
            and sub.args[0].value.startswith("/")
        ):
            paths.add(sub.args[0].value.rstrip("/") or "/")
    return paths


def cross_method_dispatch_gaps(
    content: str,
) -> list[tuple[str, str, list[str]]]:
    """Per-dispatch 405 gaps in one file's source text (BACKLOG #116).

    Returns (class name, method name, known-but-unserved paths)
    for every do_*/_handle_* dispatch that neither serves nor
    answers 405 for a path some other dispatch of the same
    handler serves: a known path with the wrong method must
    answer 405, not fall through to the dispatch's 404 branch
    (Task C at 57c7643: POST /stats and GET /ingest answered 404;
    the one passing run carried explicit 405 branches in both
    dispatches). A dispatch containing a 405 response answers
    for the wrong-method case and reports no gap.

    BACKLOG #135 blanket extension: a dispatch that SERVES paths,
    contains a 405, but contains no 404 at all cannot discriminate
    — every unserved path, known or unknown, falls into its 405
    branch, so unknown routes are answered 405 instead of 404.
    Such a dispatch is reported with its missing known paths plus
    the "<unknown routes>" marker. Extra-method responders that
    serve no paths of their own (a lone do_DELETE answering 405)
    are judged by blanket_405_dispatch_gaps, not here — #116's
    fixtures pin that shape as this probe's clean case.
    """
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return []
    classes = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    }
    gaps: list[tuple[str, str, list[str]]] = []
    for name, class_node in classes.items():
        if not _is_handler_class(classes, class_node, frozenset({name})):
            continue
        methods = _effective_methods(classes, class_node, frozenset({name}))
        dispatches = {
            method_name: method
            for method_name, method in methods.items()
            if method_name.startswith("do_") or method_name.startswith("_handle_")
        }
        served = {
            method_name: _dispatch_served_paths(method)
            for method_name, method in dispatches.items()
        }
        has_405 = {
            method_name: any(
                isinstance(sub, ast.Constant) and sub.value == 405
                for sub in ast.walk(method)
            )
            for method_name, method in dispatches.items()
        }
        has_404 = {
            method_name: any(
                isinstance(sub, ast.Constant) and sub.value == 404
                for sub in ast.walk(method)
            )
            for method_name, method in dispatches.items()
        }
        # Delegation: do_GET commonly forwards to a _handle_get
        # helper — the delegating method serves (and 405s) what
        # its target serves. Resolve to a fixpoint.
        delegates = {
            method_name: {
                sub.func.attr
                for sub in ast.walk(method)
                if isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id == "self"
                and sub.func.attr in dispatches
            }
            for method_name, method in dispatches.items()
        }
        changed = True
        while changed:
            changed = False
            for method_name, targets in delegates.items():
                for target in targets:
                    if not served[target] <= served[method_name]:
                        served[method_name] |= served[target]
                        changed = True
                    if has_405[target] and not has_405[method_name]:
                        has_405[method_name] = True
                        changed = True
                    if has_404[target] and not has_404[method_name]:
                        has_404[method_name] = True
                        changed = True
        known: set[str] = set()
        for paths in served.values():
            known |= paths
        for method_name, method in dispatches.items():
            missing = sorted(known - served[method_name])
            if has_405[method_name]:
                # BACKLOG #135: a serving dispatch whose 405 has
                # no 404 fallthrough answers 405 on unknown routes
                # too — a blanket gap, not coverage.
                if served[method_name] and not has_404[method_name]:
                    gaps.append(
                        (name, method_name, sorted(missing + ["<unknown routes>"]))
                    )
                continue
            if not missing:
                continue
            gaps.append((name, method_name, missing))
    return gaps


def _dispatch_path_literals(func: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    """Every path literal a dispatch discriminates on.

    _dispatch_served_paths covers direct comparisons and
    startswith prefixes; this wider net also sees literals inside
    tuple/list/set membership checks (``path in ("/a", "/b")``),
    which a discriminating wrong-method responder commonly uses.
    """
    literals: set[str] = set()
    for sub in ast.walk(func):
        if isinstance(sub, ast.Constant) and isinstance(sub.value, str) and sub.value.startswith("/"):
            literals.add(sub.value.rstrip("/") or "/")
    return literals


def blanket_405_dispatch_gaps(
    content: str,
) -> list[tuple[str, str, list[str]]]:
    """Extra-method dispatches answering 405 for EVERY route (#135).

    Returns (class name, method name, known paths) for every
    dispatch that serves no path itself, contains a 405 response,
    and discriminates on no path literal anywhere (directly or via
    a delegated helper): it answers 405 on unknown routes, where
    the contract owes 404 (Task C at 99411ee runs 2/4: do_PUT /
    do_DELETE / do_PATCH as bare ``_send(405)`` bodies while the
    GET/POST dispatches 404 unknown routes). The listed paths are
    the handler's known routes — the only routes that may receive
    its 405. A responder that checks the path (known -> 405,
    unknown -> 404) reports no gap.
    """
    try:
        tree = ast.parse(content)
    except (SyntaxError, ValueError):
        return []
    classes = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    }
    gaps: list[tuple[str, str, list[str]]] = []
    for name, class_node in classes.items():
        if not _is_handler_class(classes, class_node, frozenset({name})):
            continue
        methods = _effective_methods(classes, class_node, frozenset({name}))
        dispatches = {
            method_name: method
            for method_name, method in methods.items()
            if method_name.startswith("do_") or method_name.startswith("_handle_")
        }
        served = {
            method_name: _dispatch_served_paths(method)
            for method_name, method in dispatches.items()
        }
        delegates = {
            method_name: {
                sub.func.attr
                for sub in ast.walk(method)
                if isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and isinstance(sub.func.value, ast.Name)
                and sub.func.value.id == "self"
                and sub.func.attr in dispatches
            }
            for method_name, method in dispatches.items()
        }
        changed = True
        while changed:
            changed = False
            for method_name, targets in delegates.items():
                for target in targets:
                    if not served[target] <= served[method_name]:
                        served[method_name] |= served[target]
                        changed = True
        known: set[str] = set()
        for paths in served.values():
            known |= paths
        if not known:
            continue
        for method_name, method in dispatches.items():
            if served[method_name]:
                continue
            if not any(
                isinstance(sub, ast.Constant) and sub.value == 405
                for sub in ast.walk(method)
            ):
                continue
            discriminates = bool(_dispatch_path_literals(method)) or any(
                _dispatch_path_literals(dispatches[target])
                for target in delegates[method_name]
            )
            if discriminates:
                continue
            gaps.append((name, method_name, sorted(known)))
    return gaps



# ── Declared duplicate errors under a Silence clause (BACKLOG #91) ──
#
# Holdout rung 2, task r2-02 (the underspecified-spec task): the
# contract exports DuplicateWaitlistEntry but pins no trigger for it;
# its Silence clause directs the implementer to resolve unpinned
# behavior to the default that "loses no data and surprises least"
# and to record the choice in DECISIONS.md. Six straight completing
# runs (passes 2-7, all 6/8 COMPLETED) produced a create() with NO
# duplicate check at all: a duplicate email silently created a second
# record (verified against the preserved worktrees: second create
# returns wl-000002, list() grows to 2, the original is untouched).
# Two runs' DECISIONS.md even stated the reject decision the code
# never implemented, and one talked itself into allowing duplicates;
# nothing in the loop could see any of it — the clause was verified
# by node declarations plus the model's own tests, and the only
# probes were declared-files and method-surface.
#
# The mechanical signature is narrow and decidable, and the probe is
# scoped to exactly it:
#   * the spec is silence-governed — some clause of the spec directs
#     unpinned behavior to a recorded, data-preserving default (it
#     names a DECISIONS.md and speaks of silence / unpinned choice);
#   * a clause declares (backticked) an error class named
#     Duplicate* — the one declared-error family whose triggering
#     condition is fully determined by the contract's own data model
#     (a unique value presented to a create operation twice). The
#     family base error (a derivation root) and InvalidTransition
#     (whose condition needs a transition table the contract may
#     never define) are deliberately NOT judged by this probe;
#   * the produced package (the spec's own directory) defines the
#     class but contains no raise site for it.
# A contract that pins its duplicate trigger (r2-01, r2-04) passes
# because conformant code raises the error; a contract with no
# Silence clause (r2-03) is out of scope by construction.

_DUPLICATE_ERROR_RE = re.compile(r"`(Duplicate[A-Za-z0-9_]*)`")
_SILENCE_TEXT_MARKERS = ("silent", "silence", "does not pin", "loses no data")


def _spec_silence_governed(clauses: list[dict[str, Any]], spec: str) -> bool:
    """True when one spec's clauses carry a Silence directive.

    The directive's mechanical signature: the spec's text names a
    DECISIONS.md decisions file AND speaks of silence / unpinned
    behavior. Both halves are required — a decisions file alone is
    bookkeeping, and silence language alone names no recorded
    default to hold the implementation to.
    """
    for clause in clauses:
        if str(clause.get("spec") or "") != spec:
            continue
        text = str(clause.get("text") or "")
        if "DECISIONS.md" in text and any(
            marker in text.lower() for marker in _SILENCE_TEXT_MARKERS
        ):
            return True
    return False


def _declared_duplicate_errors(
    clauses: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], str]]:
    """(clause, error name) pairs for declared Duplicate* errors.

    Only clauses of silence-governed specs are returned: outside
    that family an unpinned duplicate error is the contract's own
    business (or pinned elsewhere in the text), not a silence the
    implementer was directed to resolve.
    """
    specs = {str(clause.get("spec") or "") for clause in clauses}
    governed = {spec for spec in specs if _spec_silence_governed(clauses, spec)}
    if not governed:
        return []
    found: list[tuple[dict[str, Any], str]] = []
    seen: set[tuple[str, str]] = set()
    for clause in clauses:
        if str(clause.get("spec") or "") not in governed:
            continue
        for name in _DUPLICATE_ERROR_RE.findall(str(clause.get("text") or "")):
            key = (str(clause["id"]), name)
            if key not in seen:
                seen.add(key)
                found.append((clause, name))
    return found


def _duplicate_error_guidance_lines(
    clauses: list[dict[str, Any]],
) -> list[str]:
    """Generation steering for a silence-governed Duplicate* error.

    Mirrors the method-surface steering (build #25): the probe
    below judges the wiring mechanically, so the clauses block
    states the requirement up front and conformant code is born,
    not repaired. Present only when a silence-governed spec in the
    clause list declares a Duplicate* error.
    """
    declared = _declared_duplicate_errors(clauses)
    if not declared:
        return []
    names = ", ".join(sorted({name for _, name in declared}))
    return [
        "",
        "DUPLICATE ERRORS UNDER A SILENCE CLAUSE (the contract "
        "deliberately leaves this behavior unpinned, and the "
        "system's probes check the wiring mechanically): the "
        f"contract declares {names} but does not pin its trigger. "
        "Resolve the silence to the data-preserving default the "
        "contract's Silence clause requires: the store operation "
        "that can encounter a duplicate (a create whose unique "
        "field already exists) MUST raise the declared duplicate "
        "error — never silently accept a second record, never "
        "overwrite the existing one — and the HTTP layer MUST map "
        "that error to 409. Wire a real raise site for the declared "
        "duplicate error in the package; a definition with no raise "
        "site fails the clause's probe. Record the choice in the "
        "decisions file the contract names.",
    ]


def _declared_optional_fields(
    clauses: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], str]]:
    """(clause, field) pairs for contract fields marked NOT required.

    A field table is a markdown table whose header carries a
    "required" column (the logstream CONTRACT.md shape: field /
    required / rule). A data row whose required cell reads "no"
    declares an optional field: the contract admits records that
    omit it. Tables without a required column (public views, type
    tables) declare nothing here.
    """
    found: list[tuple[dict[str, Any], str]] = []
    seen: set[tuple[str, str]] = set()
    for clause in clauses:
        required_col: int | None = None
        for line in str(clause.get("text") or "").splitlines():
            stripped = line.strip()
            if not stripped.startswith("|"):
                required_col = None
                continue
            cells = [cell.strip() for cell in stripped.strip("|").split("|")]
            lowered = [cell.lower() for cell in cells]
            if "required" in lowered:
                required_col = lowered.index("required")
                continue
            if required_col is None or required_col >= len(cells):
                continue
            if all(set(cell) <= set("-: ") for cell in cells):
                continue  # the header separator row
            if cells[required_col].lower() != "no":
                continue
            name = cells[0].strip("`").strip()
            if not name:
                continue
            key = (str(clause["id"]), name)
            if key not in seen:
                seen.add(key)
                found.append((clause, name))
    return found


def _optional_field_guidance_lines(
    clauses: list[dict[str, Any]],
) -> list[str]:
    """Generation steering for contracts with optional record fields.

    Mirrors the method-surface steering (build #25) and the
    duplicate-error steering: state the requirement up front so
    conformant validators are born, not repaired. Verification
    #8's collapse diagnostic (2026-12-11) proved the failure this
    prevents: in 3 of 18 runs the generated store validator
    required the record's key set to EQUAL the full allowed set
    (``set(record.keys()) != allowed_keys`` -> raise), although
    the contract pins the extra key as NOT required and the
    contract's own tests ingest records that omit it -- every such
    run collapsed to 6/22, the whole ingest-downstream test family
    failing together. The subset rule (required subset-of keys
    subset-of allowed) is the contract's actual rule: "exactly
    these keys" bounds the allowed set; it does not make every
    allowed key mandatory.
    """
    declared = _declared_optional_fields(clauses)
    if not declared:
        return []
    names = ", ".join(sorted({name for _, name in declared}))
    return [
        "",
        "OPTIONAL RECORD FIELDS (the contract's field table marks "
        f"{names} NOT required): a record validator must check "
        "required \u2286 keys \u2286 allowed -- reject a record "
        "only when a REQUIRED key is missing or a key outside the "
        "allowed set is present. NEVER require the record's key "
        "set to equal the full allowed set: no equality check of "
        "the record's keys against a set that includes optional "
        "fields (no set(record) == allowed_keys, and no rejection "
        "on set(record) != allowed_keys). An absent optional field "
        "is valid and takes the contract's stated default (absent "
        "or null -> stored null). The generated tests must include "
        "at least one ingest of a record that OMITS each optional "
        "field.",
    ]


_QUERY_PARAM_RE = re.compile(
    r"`(?:GET|POST|PUT|DELETE|PATCH|HEAD|OPTIONS)\s+(/[^`\s]+)`"
    r"\s+accepts\s+one\s+query\s+parameter,\s*`(\w+)`"
)


def _declared_query_routes(
    clauses: list[dict[str, Any]],
) -> list[tuple[dict[str, Any], str, str]]:
    """(clause, route, param) for routes given a query parameter.

    The logstream CONTRACT.md shape: a prose sentence after the
    route table -- "`GET /stats` accepts one query parameter,
    `source`" / "`GET /records/recent` accepts one query
    parameter, `limit`". Only that explicit declaration counts:
    a route with no named query parameter declares nothing here.
    """
    found: list[tuple[dict[str, Any], str, str]] = []
    seen: set[tuple[str, str]] = set()
    for clause in clauses:
        for match in _QUERY_PARAM_RE.finditer(str(clause.get("text") or "")):
            route, param = match.group(1), match.group(2)
            key = (str(clause["id"]), route)
            if key not in seen:
                seen.add(key)
                found.append((clause, route, param))
    return found


def _query_routing_guidance_lines(
    clauses: list[dict[str, Any]],
) -> list[str]:
    """Generation steering for contracts with query-bearing routes.

    Mirrors the optional-field steering: state the requirement up
    front so conformant handlers are born, not repaired.
    Verification #8's residual diagnostic (2026-12-11) proved the
    failure this prevents: in 19 of 36 runs the generated handler
    routed on the raw request path (``path = self.path``, query
    string included) instead of ``urlparse(self.path).path``, so
    every query-carrying request missed the route table and
    returned 404 -- /records/recent and /stats failed as a pair
    (44 lost checks) while query-less /health passed. The runs'
    own generated tests never exercised a query-string request,
    so the defect was invisible inside the run.
    """
    declared = _declared_query_routes(clauses)
    if not declared:
        return []
    routes = ", ".join(
        sorted({f"{route}?{param}=" for _, route, param in declared})
    )
    return [
        "",
        "QUERY-STRING ROUTING (the contract gives query parameters "
        f"to: {routes}): route dispatch MUST match on the parsed "
        "path -- urlparse(self.path).path -- never on the raw "
        "request path. The raw self.path includes the query "
        "string, so a handler that routes on it (path = self.path, "
        "or equality/membership tests against the raw path) "
        "returns 404 for every query-carrying request even though "
        "the route exists. Parse the query string separately "
        "(urlparse(self.path).query / parse_qs) and read the "
        "contract's query parameters from it. The generated tests "
        "must include at least one query-carrying request for "
        "EACH query-bearing route (a request whose URL carries "
        "its query parameter, e.g. ?limit= / ?source= in the "
        "style of the contract's routes), so a raw-path routing "
        "defect fails the run's own tests instead of passing "
        "them silently.",
    ]


def _declares_health_count(clauses: list[dict[str, Any]]) -> bool:
    """True when the contract pins a /health route returning a count.

    The logstream shape: an HTTP clause whose route table carries
    `GET /health` answering {"status": "ok", "count": <total
    records>}, while the store clause pins the public aggregate
    stats() whose shape carries "count". Both halves must be
    present -- a /health route with no count, or a count with no
    /health route, declares nothing here.
    """
    texts = [str(clause.get("text") or "") for clause in clauses]
    has_health = any("/health" in text and "count" in text for text in texts)
    has_stats = any("stats(" in text and '"count"' in text for text in texts)
    return has_health and has_stats


def _health_count_guidance_lines(
    clauses: list[dict[str, Any]],
) -> list[str]:
    """Generation steering for a /health route that reports a count.

    Verification #8's residual diagnostic (2026-12-11), family C:
    in 2 runs (plus the health errors inside runs 19 and 29) the
    generated /health handler read the count as
    ``len(store.records)`` -- but the generated store exposes its
    records privately as ``_records``, so the handler raised
    AttributeError and /health errored while every other route
    worked. The store's public aggregate is the contract-pinned
    way to count: handlers must go through it, never reach into
    the store's record storage under either spelling.
    """
    if not _declares_health_count(clauses):
        return []
    return [
        "",
        "HEALTH COUNT (the contract's /health route returns the "
        "total record count): the /health handler must obtain "
        "the count through the store's PUBLIC API only -- "
        "store.stats()['count'] -- never by accessing the "
        "store's record storage directly from server.py: no "
        "store.records and no store._records (the store keeps "
        "its records in a private attribute; reaching for either "
        "spelling from the HTTP layer raises AttributeError or "
        "couples the handler to a storage detail the contract "
        "does not pin). Every value a handler needs from the "
        "store comes from a public store method the contract "
        "declares (stats(), recent(), windows(), ...), under "
        "exactly the name the contract gives it.",
    ]

def _handler_references(node: ast.AST, name: str) -> bool:
    """True when an except-handler type expression names ``name``."""
    if isinstance(node, ast.Name):
        return node.id == name
    if isinstance(node, ast.Attribute):
        return node.attr == name
    if isinstance(node, ast.Tuple):
        return any(_handler_references(elt, name) for elt in node.elts)
    return False


def _class_sites(
    package_dir: Path, name: str
) -> tuple[bool, bool, bool, list[Path]]:
    """(defined, raised, handled, defining files) for one class.

    AST over every .py file under the directory (the produced
    package is flat by contract, but a subpackage costs nothing).
    An unparseable file proves nothing and is skipped — the
    run's own tests judge broken syntax, not this probe.
    ``handled`` is True when some ``except`` handler in the
    package names the class (BACKLOG #108 Fix 3: the HTTP layer
    that must map the error, conventionally to 409, is ungated
    by a raise-site check alone).
    """
    defined = False
    raised = False
    handled = False
    defining: list[Path] = []
    if not package_dir.is_dir():
        return (False, False, False, [])
    for path in sorted(package_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except (OSError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and node.name == name:
                defined = True
                if path not in defining:
                    defining.append(path)
            elif isinstance(node, ast.Raise) and node.exc is not None:
                target = node.exc.func if isinstance(node.exc, ast.Call) else node.exc
                if isinstance(target, ast.Name) and target.id == name:
                    raised = True
                elif isinstance(target, ast.Attribute) and target.attr == name:
                    raised = True
            elif isinstance(node, ast.ExceptHandler) and node.type is not None:
                if _handler_references(node.type, name):
                    handled = True
    return (defined, raised, handled, defining)


def _class_raise_sites(
    package_dir: Path, name: str
) -> tuple[bool, bool]:
    """(defined, raised) for one class name across a package dir."""
    defined, raised, _handled, _files = _class_sites(package_dir, name)
    return (defined, raised)


def _declared_duplicate_error_records(
    clauses: list[dict[str, Any]], root: Path
) -> list[dict[str, Any]]:
    """Probe records for declared Duplicate* errors (BACKLOG #91).

    One record per (clause, error name). No record when the class
    is not defined in the produced package at all: a missing class
    is an import-surface defect the run's tests already judge, and
    this probe's question is narrower — a DEFINED duplicate error
    that nothing raises is a duplicate silently accepted.
    """
    records: list[dict[str, Any]] = []
    for clause, name in _declared_duplicate_errors(clauses):
        spec = str(clause.get("spec") or "")
        package_dir = root / PurePosixPath(spec).parent
        defined, raised, handled, defining = _class_sites(package_dir, name)
        if not defined:
            continue
        ok = raised and handled
        if ok:
            detail = (
                f"{name} is declared by this clause and raised in "
                f"{PurePosixPath(spec).parent.as_posix()}, and an "
                "except handler in the package references it: the "
                "duplicate condition is wired to a rejection."
            )
        elif not raised:
            detail = (
                f"{name} is declared by this clause and defined in "
                f"{PurePosixPath(spec).parent.as_posix()} but never "
                "raised there: a duplicate submission is silently "
                "accepted (a second record is created) instead of "
                "rejected. The contract's Silence clause requires "
                "the data-preserving default — the operation that "
                f"can encounter a duplicate must raise {name} (and "
                "the HTTP layer must map it, conventionally 409)."
            )
        else:
            detail = (
                f"{name} is declared by this clause and raised in "
                f"{PurePosixPath(spec).parent.as_posix()} but no "
                "except handler in the package references it: the "
                "HTTP layer does not map it (conventionally 409), "
                "so a duplicate surfaces as an unhandled error "
                "instead of a conflict rejection."
            )
        record: dict[str, Any] = {
            "clause_id": str(clause["id"]),
            "probe": "declared_duplicate_error",
            "ok": ok,
            "detail": detail,
        }
        # BACKLOG #108 Fix 1: name the defining file when exactly
        # one file defines the class, so probe_suspect_map and the
        # repair seams can target it (a static-probe record with
        # no "file" key left every seam declining).
        if len(defining) == 1:
            try:
                record["file"] = defining[0].relative_to(root).as_posix()
            except ValueError:
                pass
        records.append(record)
    return records


def run_contract_probes(
    clauses: list[dict[str, Any]], repo_root: str | Path
) -> list[dict[str, Any]]:
    """Run every clause's deterministic probes against the tree.

    One record per (clause, probe): {clause_id, probe, ok, detail}.
    A clause with no mechanically checkable content produces no
    records — its verification rides its verification node alone.
    Live-probe runners (below) append their records after the
    static ones; a runner that does not recognize the clause set
    returns nothing.
    """
    root = Path(repo_root)
    results: list[dict[str, Any]] = []
    for clause in clauses:
        clause_id = str(clause["id"])
        declared = clause.get("declared_files") or []
        if declared:
            missing = [
                name for name in declared if not (root / str(name)).is_file()
            ]
            results.append(
                {
                    "clause_id": clause_id,
                    "probe": "declared_files",
                    "ok": not missing,
                    "detail": (
                        "declared files present: " + ", ".join(map(str, declared))
                        if not missing
                        else "declared files missing: " + ", ".join(missing)
                    ),
                }
            )
        if clause.get("method_surface"):
            ok, detail = _handler_surface_ok(root, str(clause.get("spec") or ""))
            results.append(
                {
                    "clause_id": clause_id,
                    "probe": "method_surface",
                    "ok": ok,
                    "detail": detail,
                }
            )
    results.extend(_declared_duplicate_error_records(clauses, root))
    for runner in _LIVE_PROBE_RUNNERS:
        results.extend(runner(clauses, root))
    return results


def probe_failures(results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [record for record in results if not record.get("ok")]


def missing_declared_files(
    record: dict[str, Any],
) -> list[str]:
    """The missing paths one failing ``declared_files`` record names.

    Parsed from the record's own detail (``declared files missing:
    a, b``), the format :func:`run_contract_probes` stamps. Any
    other record shape yields no paths.
    """
    if not isinstance(record, dict) or record.get("probe") != "declared_files":
        return []
    if record.get("ok"):
        return []
    detail = str(record.get("detail") or "")
    marker = "declared files missing:"
    if marker not in detail:
        return []
    tail = detail.split(marker, 1)[1].strip()
    return [name.strip() for name in tail.split(",") if name.strip()]


def deterministic_declared_file_content(
    missing: str, repo_root: str | Path
) -> str | None:
    """Contract-pinned content for a missing declared file, or None.

    Deterministic direct repair (run-347 slice, 2027-01-02): some
    declared files have exactly one mechanical content the contract
    can pin, so creating them needs no planner / model at all:

    - ``__init__.py``: an empty package marker.
    - ``__main__.py``: delegate to ``main()`` of a sibling module
      (``server.py`` preferred) in the same package that defines
      ``def main(`` -- the ``python -m <package>`` entry point the
      contract's server-construction clause names.

    Anything else returns None: the repair is declined, never
    guessed.
    """
    root = Path(repo_root)
    rel = Path(str(missing))
    if rel.name == "__init__.py":
        return '"""Package marker (deterministic direct repair)."""\n'
    if rel.name != "__main__.py":
        return None
    parent = root / rel.parent
    if not parent.is_dir():
        return None
    candidates = sorted(parent.glob("*.py"))
    candidates.sort(key=lambda p: (p.name != "server.py", p.name))
    for sibling in candidates:
        if sibling.name in ("__main__.py", "__init__.py"):
            continue
        try:
            text = sibling.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        if "def main(" not in text:
            continue
        parts = rel.parent.parts
        if parts:
            module = ".".join(parts) + f".{sibling.stem}"
            import_line = f"from {module} import main"
        else:
            import_line = f"from {sibling.stem} import main"
        return (
            '"""Module entry point (deterministic direct repair)."""\n'
            "\n"
            f"{import_line}\n"
            "\n"
            'if __name__ == "__main__":\n'
            "    main()\n"
        )
    return None


def attempt_declared_files_direct_repair(
    clauses: list[dict[str, Any]], repo_root: str | Path
) -> list[dict[str, Any]]:
    """Attempt deterministic direct repair of missing declared files.

    One attempt record per missing declared file across ``clauses``:
    ``created`` when the contract-pinned content above was written,
    ``declined`` (with the reason) otherwise. This is the direct
    repair path a ``declared_files`` probe failure must take before
    the failure can reach the verdict seam (run-347 slice).
    """
    root = Path(repo_root)
    attempts: list[dict[str, Any]] = []
    seen: set[str] = set()
    for clause in clauses or []:
        if not isinstance(clause, dict):
            continue
        for name in clause.get("declared_files") or []:
            rel = str(name)
            if rel in seen or (root / rel).is_file():
                continue
            seen.add(rel)
            content = deterministic_declared_file_content(rel, root)
            if content is None:
                attempts.append(
                    {
                        "file": rel,
                        "clause_id": str(clause.get("id") or ""),
                        "probe": "declared_files",
                        "status": "declined",
                        "detail": (
                            "no deterministic contract-pinned content "
                            "for this declared file; repair not guessed"
                        ),
                    }
                )
                continue
            target = root / rel
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
            except OSError as exc:
                attempts.append(
                    {
                        "file": rel,
                        "clause_id": str(clause.get("id") or ""),
                        "probe": "declared_files",
                        "status": "declined",
                        "detail": f"write failed: {type(exc).__name__}: {exc}",
                    }
                )
                continue
            attempts.append(
                {
                    "file": rel,
                    "clause_id": str(clause.get("id") or ""),
                    "probe": "declared_files",
                    "status": "created",
                    "detail": "deterministic contract-pinned content written",
                }
            )
    return attempts


def probe_suspect_map(
    failures: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """The repair suspect a set of probe failures names (build #12).

    Live-probe records carry the produced file they exercised
    (the "file" key); grouping the FAILED records by that file
    yields a suspect only when the failures name exactly one
    file — the seams' all-or-nothing confidence standard,
    computed from the probe's own records, never from model
    output. Returns {"file": <repo-relative path>, "flows":
    [{flow, clause_id, probe, detail}, ...]} with one entry per
    distinct failed flow, in record order; None when no failed
    record names a file (a static-probe failure set, or a
    pre-#12 record set) or the failures span more than one file.

    Exam arm #21 is why this exists: its three re-plan cycles
    each carried precise per-flow smoke diagnostics against
    exactly one produced file, yet both repair seams declined —
    local_repair for want of a unique suspect, scoped_edit for
    want of diagnostics — because a node timeout names neither,
    and the only repair that ever fired was the wholesale
    re-plan rewrite. The failed flows below stand in for the
    failing tests a seam's targeting consumes: their count is
    judged against the same suspect cap.
    """
    by_file: dict[str, list[dict[str, Any]]] = {}
    for record in failures:
        if not isinstance(record, dict) or record.get("ok"):
            continue
        path = record.get("file")
        if not isinstance(path, str) or not path:
            continue
        by_file.setdefault(path, []).append(record)
    if len(by_file) != 1:
        return None
    path, records = next(iter(by_file.items()))
    flows: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for record in records:
        flow = record.get("flow")
        flow_name = flow if isinstance(flow, str) else ""
        detail = str(record.get("detail") or "")
        key = (flow_name, detail)
        if key in seen:
            continue
        seen.add(key)
        flows.append(
            {
                "flow": flow_name,
                "clause_id": str(record.get("clause_id") or ""),
                "probe": str(record.get("probe") or ""),
                "detail": detail,
            }
        )
    if not flows:
        return None
    return {"file": path, "flows": flows}


def repair_family_key(
    record: dict[str, Any],
) -> tuple[str, str, str] | None:
    """The repair-family key of one probe record (campaign build #33).

    (clause_id, probe, file) — the contract's own identity for one
    measured behavior: one clause's section, measured by one probe,
    against one produced file. Records that do not name all three
    (a static probe with no file, a flow-less summary) have no
    family: None. Derived from the record's fields only, never
    from model output — probe_suspect_map's standard, one level up.
    """
    if not isinstance(record, dict):
        return None
    clause_id = record.get("clause_id")
    probe = record.get("probe")
    path = record.get("file")
    if not isinstance(clause_id, str) or not clause_id:
        return None
    if not isinstance(probe, str) or not probe:
        return None
    if not isinstance(path, str) or not path:
        return None
    return (clause_id, probe, path)


def repair_family_scope(
    records: list[dict[str, Any]],
    key: tuple[str, str, str],
) -> list[dict[str, Any]]:
    """Every record of one repair family, in probe-run order (#33).

    The scope enumeration for direct repair: a defect's family is
    the full set of measurements its probe took against the shared
    behavior — the failing records are co-defects of one root, the
    passing records are standing constraints a repair must keep
    green. Arm #41 is why this exists: four repair passes patched
    the pairing confirm flow one record at a time and never
    produced the one-line unwrap the records jointly force,
    because no obligation ever saw its siblings (the diagnostic
    battery repaired the same defects only when its spec named
    the full scope). Projected to the fields an obligation
    renders; defect ids use lineage.defect_id_for_record's
    formula, restated here to keep this module import-free of
    the lineage recorder.
    """
    scope: list[dict[str, Any]] = []
    for record in records:
        if repair_family_key(record) != key:
            continue
        clause_id = str(record.get("clause_id") or "")
        probe = str(record.get("probe") or "")
        flow = record.get("flow")
        defect_id = (
            f"{clause_id}::{probe}::{flow}"
            if flow
            else f"{clause_id}::{probe}"
        )
        scope.append(
            {
                "defect_id": defect_id,
                "clause_id": clause_id,
                "probe": probe,
                "flow": flow if isinstance(flow, str) else None,
                "ok": bool(record.get("ok")),
                "detail": str(record.get("detail") or ""),
                "file": str(record.get("file") or ""),
            }
        )
    return scope


def probe_flips(
    baseline_records: list[dict[str, Any]],
    fresh_records: list[dict[str, Any]],
    *,
    target: str,
) -> list[dict[str, Any]]:
    """Passing measurements a patch turned failing (build #34).

    The post-patch re-probe comparison for direct repair: for
    the affected file, every measurement identity — (clause_id,
    probe, flow), the defect-id formula — that was PASSING in
    the baseline and is failing, or absent, in the fresh run is
    a flip: the patch regressed behavior nobody had diagnosed
    as broken. A measurement failing in the baseline is never a
    flip (moving it is the repair's whole purpose), and records
    naming another file are not this patch's blast radius.
    Projected like repair_family_scope's entries, in baseline
    (probe-run) order.
    """
    fresh_by_key: dict[tuple[str, str, Any], dict[str, Any]] = {}
    for record in fresh_records:
        if not isinstance(record, dict) or record.get("file") != target:
            continue
        key = (
            str(record.get("clause_id") or ""),
            str(record.get("probe") or ""),
            record.get("flow"),
        )
        if key not in fresh_by_key:
            fresh_by_key[key] = record
    flips: list[dict[str, Any]] = []
    seen: set[tuple[str, str, Any]] = set()
    for record in baseline_records:
        if not isinstance(record, dict) or record.get("file") != target:
            continue
        if not record.get("ok"):
            continue
        clause_id = str(record.get("clause_id") or "")
        probe = str(record.get("probe") or "")
        flow = record.get("flow")
        key = (clause_id, probe, flow)
        if key in seen:
            continue
        seen.add(key)
        fresh = fresh_by_key.get(key)
        if fresh is not None and fresh.get("ok"):
            continue
        defect_id = (
            f"{clause_id}::{probe}::{flow}"
            if flow
            else f"{clause_id}::{probe}"
        )
        if fresh is None:
            detail = (
                "the measurement no longer exists on the "
                "patched tree — the probe produced no record "
                "for it"
            )
        else:
            detail = str(fresh.get("detail") or "")
        flips.append(
            {
                "defect_id": defect_id,
                "clause_id": clause_id,
                "probe": probe,
                "flow": flow if isinstance(flow, str) else None,
                "ok": False,
                "detail": detail,
                "file": target,
            }
        )
    return flips


# ── Live probes (campaign build #6) ────────────────────────────────
#
# The static probes read the tree; they cannot see behavior that
# exists only at runtime. Exam arm #15 shipped a pairing server
# whose register flow answered valid POSTs with 400 and whose
# confirm/poll flows hung — invisible to declared_files and
# method_surface, fatal to the plan's own test node, which timed
# out twice and ended the run. A live probe exercises the produced
# code for real and records per-flow outcomes in the same record
# shape, so a live failure forces re-plans through exactly the
# channel a static failure uses.
#
# Live probes are registered runners: each takes (clauses, root)
# and returns records, or [] when the clause set is not its
# contract family. A runner is family-specific by nature — it must
# know how to boot the family's server and which flows its
# contract pins — so the pairing runner below is the first entry,
# and a new contract family adds a runner here; the loop and the
# verdict gate need no changes.

# Hard bounds. The overall deadline is the probe's contract with
# the loop: a probe run completes or is killed within it, and a
# probe-internal timeout is a probe FAILURE record, never a loop
# stall.
_SMOKE_OVERALL_TIMEOUT_S = 20.0
_SMOKE_BOOT_TIMEOUT_S = 5.0
_SMOKE_REQUEST_TIMEOUT_S = 3.0

# The probe's fixed identity: same tree, same requests, same
# outcome. The code matches the contract's ^[A-Z]{2,}-\d{4}$ rule
# and the nonce its 32-hex rule.
_SMOKE_CODE = "SMOKE-0001"
_SMOKE_NONCE = "0123456789abcdef" * 2
_SMOKE_MACHINE_ID = "smoke-probe-machine"
_SMOKE_TOKEN = "<redacted>"
_SMOKE_CREDENTIALS = {"smoke_probe": "bundle"}

_PAIRING_SERVER_PATH = "freetalon/pairing/server.py"
_PAIRING_MAIN_PATH = "freetalon/pairing/__main__.py"

# The boot program: the contract's own construction surface
# (server.py's make_server over store.py's PairingStore), bound to
# an ephemeral port whose number is the program's first stdout
# line. Booting through make_server exercises the construction
# clause for real and learns the bound port with no race and no
# fixed port; the entry-point module itself (python -m
# freetalon.pairing) stays covered by the declared_files probe.
_SMOKE_BOOTSTRAP = """\
import os

from freetalon.pairing.server import make_server
from freetalon.pairing.store import PairingStore

store = PairingStore(os.environ["FREETALON_PAIRING_STORE_PATH"])
server = make_server(
    store,
    os.environ.get("FREETALON_PAIRING_TOKEN"),
    host="127.0.0.1",
    port=0,
)
print(f"SMOKE_PORT {server.server_address[1]}", flush=True)
server.serve_forever()
"""


def _smoke_http(
    port: int,
    method: str,
    path: str,
    *,
    body: dict[str, Any] | None = None,
    token: str | None = None,
    timeout: float,
) -> tuple[int, bytes]:
    """One HTTP request against the probe server (loopback only).

    Raises OSError / http.client.HTTPException on transport
    failure, timeouts included — the caller records those as flow
    failures, never as probe crashes.
    """
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers: dict[str, str] = {}
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        connection.request(method, path, body=data, headers=headers)
        response = connection.getresponse()
        return response.status, response.read()
    finally:
        connection.close()


def _smoke_requester(port: int, deadline: float):
    """The deadline-aware request closure the live flows share.

    Returns request(name, method, path, **kwargs) ->
    ((status, body), None) on an answered request, or
    (None, detail) when the request could not be attempted
    inside the deadline or failed at transport — the caller
    records those as flow failures, never as probe crashes.
    """

    def request(name, method, path, **kwargs):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, (
                f"{name}: not attempted — the probe's overall "
                f"{_SMOKE_OVERALL_TIMEOUT_S:.0f}s deadline was spent "
                "by earlier flows"
            )
        timeout = min(_SMOKE_REQUEST_TIMEOUT_S, remaining)
        try:
            outcome = _smoke_http(port, method, path, timeout=timeout, **kwargs)
        except TimeoutError:
            return None, (
                f"{name}: {method} {path} timed out after "
                f"{timeout:.1f}s — the server did not answer "
                "(a hang, not an error response)"
            )
        except (OSError, http.client.HTTPException) as exc:
            return None, f"{name}: {method} {path} failed at transport: {exc}"
        return outcome, None

    return request


def _pairing_smoke_flows(
    port: int, deadline: float
) -> list[tuple[str, bool, str]]:
    """The pairing contract's core flows, exercised in order.

    Each entry: (flow, ok, detail). The expectations are the
    contract's pinned status table (CONTRACT.md, HTTP API + poll
    table + the routing sentences), checked exactly. Campaign
    build #16: a flow passes only on the contract's own status,
    and a status detail carries the machine-readable fact
    ("<flow>_status: expected X, got Y") that the re-plan brief
    renders verbatim:

    - register: a valid FRESH registration answers 201
      ("`201` new, `200` idempotent"). The probe boots a fresh
      store, so its code is new — a 200 here is the idempotent
      answer leaking onto a creation (arm #25's plan removed
      the is_new->201 branch, and the old (200, 201) check read
      that regression as a pass).
    - register_idempotent: the same registration repeated
      (same code + nonce + machine_id) answers 200 — the row's
      other half; a server that always answers 201 fails here.
    - poll_pending: a pending code polls 404 (poll table).
    - confirm_bad_credentials: confirm with the operator token
      but an EMPTY bundle answers 400 ("`400` invalid bundle" —
      a bundle must be a non-empty object). Runs while the
      record is still pending; a server that confirms anyway
      (arm #25 answered 200) fails here.
    - confirm: confirm with the operator token and a valid
      bundle answers 200.
    - poll_claim: the claiming poll answers 200 with the
      bundle (poll table — exactly once).
    - poll_claimed: the same poll again answers 410 with the
      claimed body (poll table: the code is burned).
    - wrong_method: a wrong method on a known path answers
      the contract's 405 — never the stdlib's 501 default.
    - unknown_route: a path the server never registered
      answers 404 (build #12).
    - wrong_method_unknown_route: a wrong method on an
      UNKNOWN path still answers 404 — "Unknown routes ->
      404"; the 405 belongs only to known paths (arm #25's
      third miss: its server answered 405 there, and no flow
      exercised the combination).

    A flow that cannot be attempted inside the overall
    deadline fails as unattempted.
    """

    request = _smoke_requester(port, deadline)

    flows: list[tuple[str, bool, str]] = []

    register_body = {
        "code": _SMOKE_CODE,
        "nonce": _SMOKE_NONCE,
        "machine_id": _SMOKE_MACHINE_ID,
        "hostname": "smoke-probe",
        "mac": "02:00:00:00:00:01",
    }

    outcome, error = request(
        "register",
        "POST",
        "/pairing/register",
        body=register_body,
    )
    if error is not None:
        flows.append(("register", False, error))
    else:
        status, _raw = outcome
        flows.append(
            (
                "register",
                status == 201,
                f"register: POST /pairing/register -> {status} "
                f"(register_status: expected 201, got {status} — "
                "the contract's register row answers 201 for a "
                "NEW code and 200 only for an idempotent "
                "re-registration; this probe registers a fresh "
                "code, so a 200 means the creation answer is "
                "missing)",
            )
        )

    outcome, error = request(
        "register_idempotent",
        "POST",
        "/pairing/register",
        body=register_body,
    )
    if error is not None:
        flows.append(("register_idempotent", False, error))
    else:
        status, _raw = outcome
        flows.append(
            (
                "register_idempotent",
                status == 200,
                f"register_idempotent: POST /pairing/register "
                f"-> {status} (register_idempotent_status: "
                f"expected 200, got {status} — the same code + "
                "nonce + machine_id re-registered is the "
                "contract's idempotent case; a 201 here means "
                "the server treated a repeat as a creation)",
            )
        )

    outcome, error = request("poll_pending", "GET", f"/pairing/{_SMOKE_CODE}")
    if error is not None:
        flows.append(("poll_pending", False, error))
    else:
        status, _raw = outcome
        flows.append(
            (
                "poll_pending",
                status == 404,
                f"poll_pending: GET /pairing/{_SMOKE_CODE} -> {status} "
                "(expected 404 — the contract's pending poll)",
            )
        )

    outcome, error = request(
        "confirm_bad_credentials",
        "POST",
        f"/pairing/{_SMOKE_CODE}/confirm",
        body={"credentials": {}},
        token=_SMOKE_TOKEN,
    )
    if error is not None:
        flows.append(("confirm_bad_credentials", False, error))
    else:
        status, _raw = outcome
        flows.append(
            (
                "confirm_bad_credentials",
                status == 400,
                f"confirm_bad_credentials: POST "
                f"/pairing/{_SMOKE_CODE}/confirm -> {status} "
                f"(confirm_bad_credentials_status: expected 400, "
                f"got {status} — an empty bundle is the "
                "contract's invalid-bundle case (`400` invalid "
                "bundle); a 200 means the server confirmed a "
                "record carrying no usable credential bundle)",
            )
        )

    outcome, error = request(
        "confirm",
        "POST",
        f"/pairing/{_SMOKE_CODE}/confirm",
        body={"credentials": _SMOKE_CREDENTIALS},
        token=_SMOKE_TOKEN,
    )
    if error is not None:
        flows.append(("confirm", False, error))
    else:
        status, _raw = outcome
        flows.append(
            (
                "confirm",
                status == 200,
                f"confirm: POST /pairing/{_SMOKE_CODE}/confirm -> "
                f"{status} (expected 200 with the operator token)",
            )
        )

    outcome, error = request("poll_claim", "GET", f"/pairing/{_SMOKE_CODE}")
    if error is not None:
        flows.append(("poll_claim", False, error))
    else:
        status, raw = outcome
        bundle_present = False
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = None
        if isinstance(payload, dict):
            bundle_present = payload.get("credentials") == _SMOKE_CREDENTIALS
        flows.append(
            (
                "poll_claim",
                status == 200 and bundle_present,
                f"poll_claim: GET /pairing/{_SMOKE_CODE} -> {status} "
                "(expected 200 with the confirmed credential bundle "
                "— the one-time claim)",
            )
        )

    outcome, error = request("poll_claimed", "GET", f"/pairing/{_SMOKE_CODE}")
    if error is not None:
        flows.append(("poll_claimed", False, error))
    else:
        status, raw = outcome
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            payload = None
        claimed_body = (
            isinstance(payload, dict) and payload.get("status") == "claimed"
        )
        flows.append(
            (
                "poll_claimed",
                status == 410 and claimed_body,
                f"poll_claimed: GET /pairing/{_SMOKE_CODE} -> "
                f"{status} (poll_claimed_status: expected 410, "
                f"got {status} — the claim burned the code, so "
                "the poll table's claimed row answers 410 with "
                "status \"claimed\")"
                + (
                    " — the status code is right but the body "
                    "does not carry status \"claimed\""
                    if status == 410 and not claimed_body
                    else ""
                ),
            )
        )

    outcome, error = request("wrong_method", "PUT", "/pairing/register")
    if error is not None:
        flows.append(("wrong_method", False, error))
    else:
        status, _raw = outcome
        flows.append(
            (
                "wrong_method",
                status == 405,
                f"wrong_method: PUT /pairing/register -> {status} "
                "(expected the contract's 405 for a known path with "
                "the wrong method"
                + (
                    " — 501 is the stdlib default the contract forbids"
                    if status == 501
                    else ""
                )
                + ")",
            )
        )

    outcome, error = request(
        "unknown_route", "GET", "/smoke-probe/no-such-route"
    )
    if error is not None:
        flows.append(("unknown_route", False, error))
    else:
        status, _raw = outcome
        flows.append(
            (
                "unknown_route",
                status == 404,
                f"unknown_route: GET /smoke-probe/no-such-route -> "
                f"{status} (expected 404 — the path is not a route "
                "the server registers"
                + (
                    "; 405 is the wrong-method answer leaking onto "
                    "unknown routes, where the contract's routing "
                    "owes a 404"
                    if status == 405
                    else ""
                )
                + ")",
            )
        )

    outcome, error = request(
        "wrong_method_unknown_route", "PUT", "/smoke-probe/no-such-route"
    )
    if error is not None:
        flows.append(("wrong_method_unknown_route", False, error))
    else:
        status, _raw = outcome
        flows.append(
            (
                "wrong_method_unknown_route",
                status == 404,
                f"wrong_method_unknown_route: PUT "
                f"/smoke-probe/no-such-route -> {status} "
                f"(wrong_method_unknown_route_status: expected "
                f"404, got {status} — unknown routes answer 404 "
                "whatever the method; 405 belongs only to a "
                "known path with the wrong method"
                + (
                    "; the wrong-method answer is leaking onto "
                    "unknown routes"
                    if status == 405
                    else ""
                )
                + ")",
            )
        )
    return flows

# ── Live method matrix (campaign builds #23 + #24) ──────────────
#
# The method-coverage diagnosis (2026-11-25): pairing's
# wrong-method miss was invisible to every deterministic check —
# the static method_surface probe passes once ANY handler beyond
# do_GET/do_POST exists, and the smoke probe sampled exactly one
# wrong method (PUT), the one the loop happened to route
# correctly, while PATCH was plan-absent in 6/6 plan versions and
# DELETE/HEAD answered a blanket 404. The set of methods a
# BaseHTTPRequestHandler can receive is closed and known in
# advance; coverage of it should be mechanical, not mnemonic.
# Build #23's matrix exercised every closed-set method beyond
# GET/POST (those ride the functional flows) against one known
# path and one unknown path. Build #24 (the sub-path grid
# diagnosis, 2026-11-25): arm #32 then failed on a cell the pair
# never sampled — GET on /pairing/<code>/confirm answered 404 —
# because the grid was one path deep. The matrix now takes the
# family's whole ROUTE TABLE: every contract route x every
# closed-set method that route does not define -> 405, with the
# unknown-path column (404 whatever the method) unchanged. The
# expectations are the contract rule both contract families state
# in the same shape (pairing CONTRACT.md: "Unknown routes → 404;
# a known path with the wrong method → 405"; CONTRACT-A states
# the identical rule, and pins the item route explicitly: a bare
# POST to /queue/jobs/<id> is 405). The 405 decision is by path
# SHAPE, before any store lookup — the pairing acceptance test
# asserts 405 on routes for a code that was never registered — so
# parameterized routes are swept with the probe's own ids (the
# smoke code, registered by the functional flows in the same
# boot; a job id minted by one setup submit). TRACE stays out:
# no contract text pins it. The matrix engages only for
# method_surface clauses — clauses whose contract text states a
# 405 rule — so the contract itself decides where the matrix
# applies. A failure's detail carries the build-#16
# machine-readable fact ("<flow>_status: expected X, got Y") plus
# the specific shape (501 stdlib default / blanket 404 / 405
# leaking onto unknown routes), and the records ride the same
# probe-failure channel as every other live flow
# (contract_probe_failures into the re-plan brief,
# probe_suspect_map to the repair seams). Flow names: build
# #23's ten keep their names (method_matrix_<method>_known /
# _unknown on the primary route); the primary route's one added
# cell is method_matrix_get_known; every other route's cells are
# method_matrix_<method>_on_<route tag>.

_METHOD_MATRIX_METHODS = ("PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")

# The full closed set both contracts live under, in contract
# order. A route's wrong methods are this set minus the methods
# the route defines.
_CLOSED_METHODS = ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS")


def _matrix_known_cell(request, name, method, path):
    """One wrong-method request against a known path (405 owed)."""
    outcome, error = request(name, method, path)
    if error is not None:
        return (name, False, error)
    status, _raw = outcome
    detail = (
        f"{name}: {method} {path} -> {status} "
        f"({name}_status: expected 405, got {status} — "
        "a known path with the wrong method answers the "
        "contract's 405"
    )
    if status == 501:
        detail += (
            "; 501 is the stdlib default — no "
            f"do_{method} handler is defined, so the "
            "method falls through to BaseHTTPRequestHandler"
        )
    elif status == 404:
        detail += (
            "; 404 is the unknown-route answer — the "
            "handler does not split known paths from "
            "unknown ones for this method (a blanket "
            "not-found)"
        )
    detail += ")"
    return (name, status == 405, detail)


def _matrix_unknown_cell(request, name, method, path):
    """One matrix-method request against an unknown path (404 owed)."""
    outcome, error = request(name, method, path)
    if error is not None:
        return (name, False, error)
    status, _raw = outcome
    detail = (
        f"{name}: {method} {path} -> {status} "
        f"({name}_status: expected 404, got {status} — "
        "unknown routes answer 404 whatever the method; "
        "405 belongs only to a known path with the wrong "
        "method"
    )
    if status == 501:
        detail += (
            "; 501 is the stdlib default — no "
            f"do_{method} handler is defined, so the "
            "method falls through to BaseHTTPRequestHandler"
        )
    elif status == 405:
        detail += (
            "; the wrong-method answer is leaking onto "
            "unknown routes"
        )
    detail += ")"
    return (name, status == 404, detail)


def _matrix_positive_cell(request, name, method, path):
    """One legitimate-method request against a known path.

    Campaign build #34: the matrix's positive control. The
    expectation is the route's OWN answer — the status the
    contract assigns this route x method pair. A bare request
    earns a correct server's success status on a read route
    (200) and its contract request/state answer on an action
    route (400/401/403/409); the cell fails only on the two
    answers the contract reserves for pairs OUTSIDE the route
    table — 405 (the wrong-method answer) and 404 (the
    unknown-route answer). Either one, on a legitimate method,
    is an over-block: the failure mode the negative-only sweep
    shipped blind in held-out A run7 (build #33).
    """
    outcome, error = request(name, method, path)
    if error is not None:
        return (name, False, error)
    status, _raw = outcome
    detail = (
        f"{name}: {method} {path} -> {status} "
        f"({name}_status: expected the route's own answer, "
        f"got {status} — a legitimate method on a known route "
        "is answered by the route; 405 belongs to a wrong "
        "method and 404 to an unknown route"
    )
    if status == 405:
        detail += (
            "; the legitimate method was refused with the "
            "wrong-method answer — an over-block, the failure "
            "this control exists to catch"
        )
    elif status == 404:
        detail += (
            "; the known route was answered as unknown — a "
            "blanket not-found over the route table"
        )
    detail += ")"
    return (name, status not in (404, 405), detail)


def _method_matrix_flows(
    request,
    *,
    routes: list[tuple[str | None, frozenset, str]],
    unknown_path: str,
    blocked_detail: str | None = None,
) -> list[tuple[str, bool, str]]:
    """The route-table method sweep (build #24; pair form in #23).

    `request` is the _smoke_requester closure. `routes` is the
    family's route table: (path, defined_methods, tag) per route,
    the PRIMARY route first — its cells keep build #23's
    method_matrix_<method>_known names, and its one added cell
    (a wrong GET or POST) is method_matrix_<method>_known too;
    every other route's cells are method_matrix_<method>_on_<tag>.
    The unknown-path column is emitted alongside the primary
    route's matrix methods, exactly as in build #23. A route whose
    path is None (its instantiation id could not be minted) emits
    its cells as failures carrying `blocked_detail` instead of
    issuing requests. Each entry: (flow, ok, detail).

    Campaign build #34 appends the positive controls after the
    sweep: for each route, one cell per method the route
    DEFINES (positive_control_<method>_known on the primary
    route, positive_control_<method>_on_<tag> elsewhere),
    derived from the same route table — a route whose path is
    None fails its controls with `blocked_detail`, exactly as
    its sweep cells do.
    """
    flows: list[tuple[str, bool, str]] = []
    primary_path = routes[0][0]
    emitted: set[tuple[str, str]] = set()
    # Build #23's columns, in their original order: the primary
    # route's matrix methods interleaved with the unknown path's.
    for method in _METHOD_MATRIX_METHODS:
        name = f"method_matrix_{method.lower()}_known"
        if primary_path is None:
            flows.append((name, False, blocked_detail or ""))
        else:
            flows.append(
                _matrix_known_cell(request, name, method, primary_path)
            )
            emitted.add((primary_path, method))
        name = f"method_matrix_{method.lower()}_unknown"
        flows.append(
            _matrix_unknown_cell(request, name, method, unknown_path)
        )
        emitted.add((unknown_path, method))
    # The route-table sweep: every route x every closed-set
    # method the route does not define, minus the cells above.
    for path, defined, tag in routes:
        for method in _CLOSED_METHODS:
            if method in defined:
                continue
            if path is not None and (path, method) in emitted:
                continue
            if tag == "known":
                name = f"method_matrix_{method.lower()}_known"
            else:
                name = f"method_matrix_{method.lower()}_on_{tag}"
            if path is None:
                flows.append((name, False, blocked_detail or ""))
            else:
                flows.append(_matrix_known_cell(request, name, method, path))
                emitted.add((path, method))
    # Campaign build #34: the positive controls (see the
    # docstring). The sweep above is negative-only — it proves
    # wrong methods are refused and cannot see a server that
    # refuses everything; these cells prove the defined methods
    # are answered.
    for path, defined, tag in routes:
        for method in _CLOSED_METHODS:
            if method not in defined:
                continue
            if tag == "known":
                name = f"positive_control_{method.lower()}_known"
            else:
                name = f"positive_control_{method.lower()}_on_{tag}"
            if path is None:
                flows.append((name, False, blocked_detail or ""))
            else:
                flows.append(
                    _matrix_positive_cell(request, name, method, path)
                )
    return flows


def _boot_pairing_server(
    root: Path, work_dir: Path
) -> tuple[subprocess.Popen[bytes] | None, int | None, str]:
    """Boot the shipped pairing server in a subprocess.

    Configuration rides the contract's own env surface, pointed
    at a throwaway store in the probe's temp dir.
    """
    return _boot_smoke_server(
        root,
        work_dir,
        _SMOKE_BOOTSTRAP,
        {
            "FREETALON_PAIRING_STORE_PATH": str(
                work_dir / "smoke-store.json"
            ),
            "FREETALON_PAIRING_TOKEN": _SMOKE_TOKEN,
        },
    )


def _boot_smoke_server(
    root: Path,
    work_dir: Path,
    bootstrap: str,
    extra_env: dict[str, str],
) -> tuple[subprocess.Popen[bytes] | None, int | None, str]:
    """Boot a contract family's server in a subprocess.

    The bootstrap program constructs the family's server via its
    contract-pinned construction surface, bound to an ephemeral
    port whose number is the program's first stdout line.
    Returns (process, port, detail): on success the process is
    serving on the port and the caller owns killing it; on
    failure the process may still be returned (hung at boot) and
    the caller kills it the same way. Configuration rides the
    contract's own env surface (extra_env), pointed at throwaway
    state in the probe's temp dir; the only network the child
    can see is the loopback it binds.
    """
    stderr_path = work_dir / "smoke-server.stderr"
    env = dict(os.environ)
    env["PYTHONPATH"] = str(root) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    env.update(extra_env)
    with stderr_path.open("wb") as stderr_file:
        proc: subprocess.Popen[bytes] = subprocess.Popen(
            [sys.executable, "-c", bootstrap],
            cwd=str(root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=stderr_file,
            start_new_session=True,
        )
    deadline = time.monotonic() + _SMOKE_BOOT_TIMEOUT_S
    port: int | None = None
    buffer = b""
    while time.monotonic() < deadline and port is None:
        if proc.poll() is not None:
            break
        ready, _, _ = select.select([proc.stdout], [], [], 0.1)
        if not ready:
            continue
        chunk = os.read(proc.stdout.fileno(), 4096)
        if not chunk:
            break
        buffer += chunk
        for line in buffer.split(b"\n"):
            if line.startswith(b"SMOKE_PORT "):
                try:
                    port = int(line.split()[1])
                except (IndexError, ValueError):
                    port = None
    if port is not None:
        return proc, port, (
            "server booted via make_server on an ephemeral port "
            "and reported it ready"
        )
    tail = ""
    try:
        tail = stderr_path.read_text(encoding="utf-8", errors="replace")[
            -400:
        ].strip()
    except OSError:
        pass
    if proc.poll() is None:
        detail = (
            f"server did not report a port within "
            f"{_SMOKE_BOOT_TIMEOUT_S:.0f}s (boot hang)"
        )
    else:
        detail = f"server exited during boot (status {proc.returncode})"
    if tail:
        detail += f"; stderr tail: {tail}"
    return proc, None, detail


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    """Kill the probe subprocess and its process group, always.

    The probe's safety rests on this running in a finally block:
    the child gets SIGKILL to its whole group (it was started in
    its own session), so no server a probe booted can outlive the
    probe — including one whose handler threads are hung.
    """
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass
    if proc.stdout is not None:
        try:
            proc.stdout.close()
        except OSError:
            pass


def _pairing_http_smoke_records(
    clauses: list[dict[str, Any]], root: Path
) -> list[dict[str, Any]]:
    """Live HTTP smoke probe for the pairing contract (build #6).

    Scoping is the contract's own: the runner engages when a
    clause declares the pairing server module. The boot record
    rides the clause(s) declaring the package entry point
    (__main__.py — the server-construction clause); the flow
    records ride the method-surface clause(s) (the HTTP API
    clause), falling back to the clauses declaring the server
    module. When the server module itself is missing there are
    no records — the declared_files probe already owns that
    failure. The whole run is bounded by _SMOKE_OVERALL_TIMEOUT_S
    and the child is killed unconditionally. Since build #23 the
    run also exercises the live method matrix (below) against
    the same booted server and appends its records under
    probe="method_matrix".
    """
    if not any(
        _PAIRING_SERVER_PATH in (clause.get("declared_files") or [])
        for clause in clauses
    ):
        return []
    if not (root / _PAIRING_SERVER_PATH).is_file():
        return []
    flow_clauses = [c for c in clauses if c.get("method_surface")]
    if not flow_clauses:
        flow_clauses = [
            c
            for c in clauses
            if _PAIRING_SERVER_PATH in (c.get("declared_files") or [])
        ]
    boot_clauses = [
        c
        for c in clauses
        if _PAIRING_MAIN_PATH in (c.get("declared_files") or [])
    ] or flow_clauses
    if not flow_clauses and not boot_clauses:
        return []
    deadline = time.monotonic() + _SMOKE_OVERALL_TIMEOUT_S
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="freetalon-smoke-") as tmp:
        proc, port, boot_detail = _boot_pairing_server(root, Path(tmp))
        try:
            for clause in boot_clauses:
                records.append(
                    {
                        "clause_id": str(clause["id"]),
                        "probe": "http_smoke_boot",
                        "ok": port is not None,
                        "detail": boot_detail,
                    }
                )
            if port is None:
                flows = [
                    (
                        "flows",
                        False,
                        f"no flow could run: {boot_detail}",
                    )
                ]
            else:
                flows = _pairing_smoke_flows(port, deadline)
            for clause in flow_clauses:
                for name, ok, detail in flows:
                    records.append(
                        {
                            "clause_id": str(clause["id"]),
                            "probe": "http_smoke",
                            "ok": ok,
                            "detail": detail,
                            # Campaign build #12: the flow's name
                            # and the one produced file the flows
                            # exercised ride the record, so the
                            # repair seams can derive a suspect map
                            # from the failures (probe_suspect_map)
                            # instead of declining for want of
                            # diagnostics.
                            "flow": name,
                            "file": _PAIRING_SERVER_PATH,
                        }
                    )
            # Campaign builds #23 + #24: the live method matrix
            # on the same booted server — build #23's known /
            # unknown path pair, widened by build #24 to the
            # contract's whole route table. The sweep runs after
            # the functional flows in the same boot, so the
            # probe's own code exists in the store for the
            # parameterized routes (the contract's 405 decision
            # is by path shape regardless of state). Records
            # carry probe="method_matrix" and the same flow/file
            # keys, so a matrix failure enters the probe-failure
            # channel and the suspect map exactly as a smoke-flow
            # failure does.
            if port is not None:
                matrix = _method_matrix_flows(
                    _smoke_requester(port, deadline),
                    routes=[
                        (
                            "/pairing/register",
                            frozenset({"POST"}),
                            "known",
                        ),
                        ("/pairing", frozenset({"GET"}), "list"),
                        (
                            f"/pairing/{_SMOKE_CODE}",
                            frozenset({"GET"}),
                            "poll",
                        ),
                        (
                            f"/pairing/{_SMOKE_CODE}/confirm",
                            frozenset({"POST"}),
                            "confirm",
                        ),
                    ],
                    unknown_path="/smoke-probe/no-such-route",
                )
                for clause in flow_clauses:
                    for name, ok, detail in matrix:
                        records.append(
                            {
                                "clause_id": str(clause["id"]),
                                "probe": "method_matrix",
                                "ok": ok,
                                "detail": detail,
                                "flow": name,
                                "file": _PAIRING_SERVER_PATH,
                            }
                        )
        finally:
            if proc is not None:
                _kill_process_tree(proc)
    return records


_JOBQUEUE_SERVER_PATH = "freetalon/jobqueue/server.py"

# The jobqueue contract's own construction surface (CONTRACT-A,
# "Server construction"): JobQueueStore(path) plus
# make_server(store, host, port), bound to an ephemeral port.
_JOBQUEUE_BOOTSTRAP = """\
import os

from freetalon.jobqueue.server import make_server
from freetalon.jobqueue.store import JobQueueStore

store = JobQueueStore(os.environ["FREETALON_JOBQUEUE_STORE_PATH"])
server = make_server(store, host="127.0.0.1", port=0)
print(f"SMOKE_PORT {server.server_address[1]}", flush=True)
server.serve_forever()
"""


def _jobqueue_mint_job_id(request) -> tuple[str | None, str]:
    """One setup submit to mint a real job id for the sweep.

    CONTRACT-A's submit: POST /queue/jobs with a payload object
    answers 201 with the job's public view, whose "id" names the
    job. Returns (job_id, "") on success; (None, detail) when the
    submit could not be attempted, was refused, or named no id —
    the caller then fails the item-route cells with that detail
    rather than sweeping an id the server never minted.
    """
    name = "method_matrix_setup"
    outcome, error = request(
        name,
        "POST",
        "/queue/jobs",
        body={"payload": {"smoke_probe": "method-matrix"}},
    )
    if error is not None:
        return None, error
    status, raw = outcome
    if status not in (200, 201):
        return None, (
            f"{name}: POST /queue/jobs -> {status} "
            f"({name}_status: expected 201, got {status} — the "
            "setup submit that mints a job id for the sub-path "
            "sweep was refused)"
        )
    try:
        view = json.loads(raw.decode("utf-8"))
        job_id = view["id"]
    except (ValueError, UnicodeDecodeError, KeyError, TypeError):
        return None, (
            f"{name}: POST /queue/jobs -> {status} but the "
            "response named no job id — the sub-path sweep has "
            "no minted id to sweep against"
        )
    return str(job_id), ""


def _jobqueue_method_matrix_records(
    clauses: list[dict[str, Any]], root: Path
) -> list[dict[str, Any]]:
    """Live method matrix for the jobqueue contract (builds #23 + #24).

    The jobqueue family gets the matrix and only the matrix:
    its functional behavior rides the static probes and the
    plan's own test nodes, but method coverage — the defect
    class the diagnosis measured on this family — is exactly
    what the matrix enumerates. Build #24 widens the matrix to
    CONTRACT-A's whole route table; the parameterized routes
    are swept against a real job id minted by one setup submit
    (the contract's 405 decision is by path shape, but the sweep
    never has to argue from a nonexistent resource). Scoping
    mirrors the pairing
    runner's: the runner engages when a clause declares the
    jobqueue server module, and the records ride the
    method-surface clause(s). When the server module itself is
    missing there are no records — the declared_files probe
    already owns that failure. Bounded by
    _SMOKE_OVERALL_TIMEOUT_S; the child is killed
    unconditionally.
    """
    if not any(
        _JOBQUEUE_SERVER_PATH in (clause.get("declared_files") or [])
        for clause in clauses
    ):
        return []
    if not (root / _JOBQUEUE_SERVER_PATH).is_file():
        return []
    flow_clauses = [c for c in clauses if c.get("method_surface")]
    if not flow_clauses:
        return []
    deadline = time.monotonic() + _SMOKE_OVERALL_TIMEOUT_S
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="freetalon-matrix-") as tmp:
        proc, port, boot_detail = _boot_smoke_server(
            root,
            Path(tmp),
            _JOBQUEUE_BOOTSTRAP,
            {
                "FREETALON_JOBQUEUE_STORE_PATH": str(
                    Path(tmp) / "smoke-store.json"
                )
            },
        )
        try:
            if port is None:
                flows = [
                    (
                        "flows",
                        False,
                        f"no method-matrix flow could run: {boot_detail}",
                    )
                ]
            else:
                requester = _smoke_requester(port, deadline)
                job_id, setup_detail = _jobqueue_mint_job_id(requester)
                item = (
                    f"/queue/jobs/{job_id}"
                    if job_id is not None
                    else None
                )
                flows = _method_matrix_flows(
                    requester,
                    routes=[
                        (
                            "/queue/jobs",
                            frozenset({"GET", "POST"}),
                            "known",
                        ),
                        ("/queue/claim", frozenset({"POST"}), "claim"),
                        (item, frozenset({"GET"}), "item"),
                        (
                            f"{item}/complete"
                            if item is not None
                            else None,
                            frozenset({"POST"}),
                            "complete",
                        ),
                        (
                            f"{item}/fail" if item is not None else None,
                            frozenset({"POST"}),
                            "fail",
                        ),
                    ],
                    unknown_path="/smoke-probe/no-such-route",
                    blocked_detail=setup_detail,
                )
            for clause in flow_clauses:
                for name, ok, detail in flows:
                    records.append(
                        {
                            "clause_id": str(clause["id"]),
                            "probe": "method_matrix",
                            "ok": ok,
                            "detail": detail,
                            "flow": name,
                            "file": _JOBQUEUE_SERVER_PATH,
                        }
                    )
        finally:
            if proc is not None:
                _kill_process_tree(proc)
    return records




# ── Store-behavior probes (campaign build #25) ─────────────────────
#
# The pairing family's second registered runner. The HTTP runner
# cannot see the store file, and that blind spot held for 18
# straight exam arms (store-ceiling diagnosis, 2026-11-25): every
# in-run check read the API view, never the bytes on disk, so a
# poll-triggered expiry that wiped memory but never persisted
# passed every status-level assertion while the credential bundle
# sat in the file indefinitely; and the corrupt-file timing
# (raise at construction vs at first use) had no machine arbiter,
# so arm #31 resolved it toward its own rewritten test. This
# runner exercises the tree's real store module directly —
# imported from the tree under test, driven through the
# contract's own clock seam (now_fn) in a temp dir — and asserts
# on the FILE. Records ride the clauses the behavior belongs to
# (expiry, persistence), so those clause states become
# probe-driven exactly as the method surface made its clause
# probe-driven in build #23: a verify-node declaration alone no
# longer verifies them, and a red flow fails them.

_PAIRING_STORE_PATH = "freetalon/pairing/store.py"
_STORE_PROBE_CODE = "STORE-0001"
_STORE_PROBE_NONCE = "0123456789abcdef" * 2
_STORE_PROBE_MACHINE_ID = "store-probe-machine"
_STORE_PROBE_SENTINEL = "store-probe-sentinel-7f3a9c1e"


def _clause_by_slug(clauses: list[dict[str, Any]], slug: str):
    """The clause whose id ends in -<slug> (C06-expiry, ...)."""
    suffix = f"-{slug}"
    for clause in clauses:
        if str(clause.get("id") or "").endswith(suffix):
            return clause
    return None


def _load_store_module(root: Path):
    """Import the tree's pairing store module by file location.

    The probe judges the tree under test, never the loop's own
    installed package, so the module loads from its path under a
    private name. Raises whatever the import raises; the runner
    turns that into failing records.
    """
    spec = importlib.util.spec_from_file_location(
        "_freetalon_store_probe", root / _PAIRING_STORE_PATH
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {_PAIRING_STORE_PATH}")
    module = importlib.util.module_from_spec(spec)
    # Dataclasses (the contract's PollOutcome) resolve their
    # module through sys.modules at decoration time; register
    # the private name for the duration of the load. The runner
    # pops it when its flows are done.
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    except BaseException:
        sys.modules.pop(spec.name, None)
        raise
    return module


def _outcome_field(outcome: Any, field: str) -> Any:
    if isinstance(outcome, dict):
        return outcome.get(field)
    return getattr(outcome, field, None)


def _store_flow_expiry_wipe(module: Any, workdir: Path) -> tuple[bool, str]:
    clock = [1_000_000.0]
    path = workdir / "store-expiry.json"
    store = module.PairingStore(
        path, ttl_seconds=100.0, now_fn=lambda: clock[0]
    )
    store.register(
        _STORE_PROBE_CODE, _STORE_PROBE_NONCE, _STORE_PROBE_MACHINE_ID
    )
    store.confirm(
        _STORE_PROBE_CODE, {"probe_sentinel": _STORE_PROBE_SENTINEL}
    )
    if _STORE_PROBE_SENTINEL.encode() not in path.read_bytes():
        return False, (
            "the sentinel credential never reached the store file "
            "after confirm — the wipe assertion has nothing to judge"
        )
    clock[0] += 200.0
    outcome = store.poll(_STORE_PROBE_CODE)
    problems = []
    status = _outcome_field(outcome, "status")
    if status != "expired":
        problems.append(
            f"poll after the TTL returned status {status!r}, "
            "expected 'expired'"
        )
    if _outcome_field(outcome, "credentials") is not None:
        problems.append(
            "poll after the TTL returned credentials, expected None"
        )
    if _STORE_PROBE_SENTINEL.encode() in path.read_bytes():
        problems.append(
            "the sentinel credential is still present in the store "
            "file bytes after the expiry poll — the wipe was not "
            "persisted in the same write as the operation"
        )
    try:
        on_disk = json.loads(path.read_text(encoding="utf-8"))
        record = (on_disk.get("records") or {}).get(_STORE_PROBE_CODE) or {}
        if record.get("status") != "expired":
            problems.append(
                f"the on-disk record status is {record.get('status')!r} "
                "after the expiry poll, expected 'expired'"
            )
    except (OSError, ValueError) as exc:
        problems.append(f"the store file is unreadable after the poll: {exc}")
    if problems:
        return False, "; ".join(problems)
    return True, (
        "the expiry poll wiped the bundle from the store file in "
        "the same write (sentinel absent, on-disk status 'expired')"
    )


def _store_flow_corrupt_raises(module: Any, workdir: Path) -> tuple[bool, str]:
    path = workdir / "store-corrupt.json"
    garbage = b"{ this is not a store file "
    path.write_bytes(garbage)
    error_type = getattr(module, "StoreCorruptError", None)
    if error_type is None:
        return False, (
            "the store module does not export StoreCorruptError, "
            "which the contract names"
        )
    try:
        module.PairingStore(
            path, ttl_seconds=100.0, now_fn=lambda: 1_000_000.0
        )
    except error_type:
        pass
    except Exception as exc:  # noqa: BLE001 - the probe reports it
        return False, (
            f"constructing the store over a corrupt file raised "
            f"{type(exc).__name__}, expected StoreCorruptError at "
            "construction"
        )
    else:
        return False, (
            "constructing the store over a corrupt file did not "
            "raise — a corrupt file must raise StoreCorruptError "
            "at construction, never load lazily or reset silently"
        )
    if path.read_bytes() != garbage:
        return False, (
            "the corrupt store file was modified by the "
            "construction attempt — a corrupt file is left "
            "byte-identical, never reset"
        )
    return True, (
        "the corrupt file raised StoreCorruptError at "
        "construction and was left byte-identical"
    )


def _store_flow_claim_burn(module: Any, workdir: Path) -> tuple[bool, str]:
    clock = [2_000_000.0]
    path = workdir / "store-claim.json"
    now_fn = lambda: clock[0]  # noqa: E731 - the contract's clock seam
    store = module.PairingStore(path, ttl_seconds=100.0, now_fn=now_fn)
    store.register(
        _STORE_PROBE_CODE, _STORE_PROBE_NONCE, _STORE_PROBE_MACHINE_ID
    )
    store.confirm(
        _STORE_PROBE_CODE, {"probe_sentinel": _STORE_PROBE_SENTINEL}
    )
    outcome = store.poll(_STORE_PROBE_CODE)
    problems = []
    if _outcome_field(outcome, "status") != "confirmed":
        problems.append(
            f"the claiming poll returned status "
            f"{_outcome_field(outcome, 'status')!r}, expected 'confirmed'"
        )
    bundle = _outcome_field(outcome, "credentials") or {}
    if not isinstance(bundle, dict) or (
        bundle.get("probe_sentinel") != _STORE_PROBE_SENTINEL
    ):
        problems.append(
            "the claiming poll did not return the confirmed bundle"
        )
    reloaded = module.PairingStore(path, ttl_seconds=100.0, now_fn=now_fn)
    second = reloaded.poll(_STORE_PROBE_CODE)
    if _outcome_field(second, "status") != "claimed":
        problems.append(
            f"a reloaded store's poll returned status "
            f"{_outcome_field(second, 'status')!r}, expected 'claimed' "
            "— the claim burn did not persist"
        )
    if _outcome_field(second, "credentials") is not None:
        problems.append(
            "a reloaded store's poll returned credentials for an "
            "already-claimed code"
        )
    if _STORE_PROBE_SENTINEL.encode() in path.read_bytes():
        problems.append(
            "the sentinel credential is still present in the store "
            "file bytes after the claim — the burn was not persisted"
        )
    if problems:
        return False, "; ".join(problems)
    return True, (
        "the claim burned in one poll and persisted across a "
        "store reload (second poll 'claimed', sentinel gone)"
    )


def _pairing_store_behavior_records(
    clauses: list[dict[str, Any]], root: Path
) -> list[dict[str, Any]]:
    """Store-behavior probe for the pairing contract (build #25).

    Scoping is the contract's own: the runner engages when a
    clause declares the pairing store module, and stays silent
    when the module itself is missing (the declared_files probe
    owns that failure). The flows run against the real module in
    a temp dir — no server, no real clock, no writes to the tree.
    """
    store_clauses = [
        clause
        for clause in clauses
        if _PAIRING_STORE_PATH in (clause.get("declared_files") or [])
    ]
    if not store_clauses:
        return []
    if not (root / _PAIRING_STORE_PATH).is_file():
        return []
    flow_targets = [
        ("store_expiry_wipe", _store_flow_expiry_wipe, "expiry"),
        ("store_corrupt_raises", _store_flow_corrupt_raises, "persistence"),
        (
            "store_claim_burn_persists",
            _store_flow_claim_burn,
            "persistence",
        ),
    ]
    try:
        module = _load_store_module(root)
        load_error = None
    except Exception as exc:  # noqa: BLE001 - reported as records
        module = None
        load_error = (
            f"the store module could not be imported: "
            f"{type(exc).__name__}: {exc}"
        )
    records: list[dict[str, Any]] = []
    with tempfile.TemporaryDirectory(
        prefix="freetalon-store-probe-"
    ) as tmp:
        workdir = Path(tmp)
        for name, flow, slug in flow_targets:
            target = _clause_by_slug(clauses, slug)
            targets = [target] if target is not None else store_clauses
            if load_error is not None:
                ok, detail = False, load_error
            else:
                try:
                    ok, detail = flow(module, workdir)
                except Exception as exc:  # noqa: BLE001 - reported
                    ok, detail = False, (
                        f"the flow errored: {type(exc).__name__}: {exc}"
                    )
            for clause in targets:
                records.append(
                    {
                        "clause_id": str(clause["id"]),
                        "probe": "store_behavior",
                        "ok": ok,
                        "detail": detail,
                        "flow": name,
                        "file": _PAIRING_STORE_PATH,
                    }
                )
    sys.modules.pop("_freetalon_store_probe", None)
    return records

# ── Notes change-request probes (#171) ─────────────────────────────
#
# The notes family's second contract (CHANGE_REQUEST.md) yields
# four clauses — C01 tags, C02 filtered listing, C03 bulk create,
# C04 what-does-not-change — with NO mechanically checkable
# surface under the pre-#171 probe set: their sections name no
# backticked .py file (declared_files=[]), only C03's section
# mentions 405 (method_surface is False for C01/C02/C04), no
# Duplicate* error is declared, and no live runner recognised the
# family. run_contract_probes therefore returned zero records for
# C01/C02/C04 and those clauses rode their verification nodes'
# self-report alone (clause coverage stalling at 0-1/4 while the
# run's checks reached 48-51/51). This runner is the missing
# probe: it exercises the tree's real notes store and HTTP server
# (loaded from the tree under test, in a temp dir, through the
# contract's own clock seam) and reports per-clause pass/fail from
# that evidence. C03's 405 method surface stays with the existing
# surface probe; its BEHAVIOUR joined this runner with Track M
# slice S5 (2026-12-22): C03 was the only family with zero
# behavioural probes, which is why the missing-title KeyError in
# create_many (store.py item["title"]) stayed invisible in-loop
# for 12 oracle runs while the gate's hidden suite scored it
# 16/17 — see the flows below.

_NOTES_STORE_PATH = "freetalon/notes/store.py"
_NOTES_SERVER_PATH = "freetalon/notes/server.py"
_NOTES_CHANGE_SPEC = "freetalon/notes/CHANGE_REQUEST.md"
_NOTES_CLAUSE_SLUGS = {
    "tags": "1-tags-on-notes",
    "filter": "2-filtered-listing",
    "bulk": "3-bulk-create",
    "invariants": "4-what-does-not-change",
}
_NOTES_CLAUSE_NUMBERS = {
    "C01": "tags",
    "C02": "filter",
    "C03": "bulk",
    "C04": "invariants",
}


def _notes_clause_key(clause: dict[str, Any]) -> str | None:
    """The notes-probe key for a clause, or None.

    A clause is a notes change-request clause only when its
    IDENTITY says so: its spec is the notes CHANGE_REQUEST.md,
    or its declared files live in the notes package. The
    section slug in the id (C01 tags, C02 filtered listing, C03
    bulk create, C04 what-does-not-change) then selects which
    flow probes it.

    Verdict layer (2026-12-27): the slug alone used to engage
    the probe. A foreign task whose clause id happened to end
    with a notes slug (the parcel-locker holdout) imported the
    notes behavioural probe against a tree with no notes
    package; the probe failed by construction, marked the
    clause failed, and drove eleven repair versions chasing a
    file that was never part of the task, while the shipped
    tree scored 17/17. Evidence is keyed to the task's own
    spec/package identity, never to an id suffix.
    """
    spec = str(clause.get("spec") or "")
    declared = clause.get("declared_files") or []
    notes_declared = any(
        str(path).startswith("freetalon/notes/")
        for path in declared
        if isinstance(path, str)
    )
    if spec and spec != _NOTES_CHANGE_SPEC and not notes_declared:
        return None
    if not spec and not notes_declared:
        return None
    clause_id = str(clause.get("id") or "")
    for key, slug in _NOTES_CLAUSE_SLUGS.items():
        if clause_id.endswith("-" + slug):
            return key
    if spec == _NOTES_CHANGE_SPEC:
        match = _CLAUSE_NUMBER_RE.search(clause_id)
        if match:
            return _NOTES_CLAUSE_NUMBERS.get(f"C{int(match.group(1)):02d}")
    return None


def _notes_target_clauses(
    clauses: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    targets: dict[str, dict[str, Any]] = {}
    for clause in clauses:
        key = _notes_clause_key(clause)
        if key is not None and key not in targets:
            targets[key] = clause
    return targets


def _load_notes_modules(root: Path):
    """Load the tree's notes package (store + server) privately.

    The server module's relative import resolves against the
    private package, so both modules are the tree's own. Raises
    whatever the import raises; the runner reports it. The
    caller pops the private names from sys.modules when done.
    """
    pkg_name = "_freetalon_notes_probe"
    notes_dir = root / "freetalon" / "notes"
    for name in [n for n in sys.modules if n == pkg_name or n.startswith(pkg_name + ".")]:
        sys.modules.pop(name, None)
    pkg_spec = importlib.util.spec_from_file_location(
        pkg_name,
        notes_dir / "__init__.py",
        submodule_search_locations=[str(notes_dir)],
    )
    if pkg_spec is None or pkg_spec.loader is None:
        raise ImportError("cannot load freetalon/notes/__init__.py")
    package = importlib.util.module_from_spec(pkg_spec)
    sys.modules[pkg_name] = package
    try:
        pkg_spec.loader.exec_module(package)
        store_mod = importlib.import_module(pkg_name + ".store")
        server_mod = importlib.import_module(pkg_name + ".server")
    except BaseException:
        for name in [n for n in sys.modules if n == pkg_name or n.startswith(pkg_name + ".")]:
            sys.modules.pop(name, None)
        raise
    return store_mod, server_mod


def _notes_raises(error_type: Any, fn: Any) -> bool:
    try:
        fn()
    except error_type:
        return True
    except Exception:  # noqa: BLE001 - a wrong error is a failure
        return False
    return False


def _notes_flow_tags_normalization(store_mod: Any, workdir: Path):
    store = store_mod.NoteStore(workdir / "tags-norm.json", now_fn=lambda: 100.0)
    view = store.create("Alpha", tags=["  Work ", "work", "Home-1"])
    if view.get("tags") != ["work", "home-1"]:
        return False, f"tags not normalized/deduped in order: {view.get('tags')!r}"
    plain = store.create("Beta")
    if plain.get("tags") != []:
        return False, f"create without tags gave {plain.get('tags')!r}, expected []"
    return True, "tags stripped/lowercased, duplicates removed in first-occurrence order, default []"


def _notes_flow_tags_validation(store_mod: Any, workdir: Path):
    invalid = getattr(store_mod, "InvalidNote", None)
    if invalid is None:
        return False, "store module does not export InvalidNote"
    store = store_mod.NoteStore(workdir / "tags-valid.json", now_fn=lambda: 100.0)
    cases = {
        "bad pattern": ["bad tag!"],
        "empty after strip": ["   "],
        "non-list": "work",
        "non-string item": [1],
        "more than 10": [f"t{i}" for i in range(11)],
    }
    for label, tags in cases.items():
        if not _notes_raises(invalid, lambda t=tags: store.create("X", tags=t)):
            return False, f"create with {label} tags did not raise InvalidNote"
    return True, "invalid tags (pattern, empty, non-list, non-string, >10) all raise InvalidNote"


def _notes_flow_tags_update(store_mod: Any, workdir: Path):
    store = store_mod.NoteStore(workdir / "tags-update.json", now_fn=lambda: 100.0)
    view = store.create("Alpha", tags=["one"])
    kept = store.update(view["id"], title="Alpha2")
    if kept.get("tags") != ["one"]:
        return False, f"update with tags=None changed tags to {kept.get('tags')!r}"
    cleared = store.update(view["id"], tags=[])
    if cleared.get("tags") != []:
        return False, f"update with tags=[] gave {cleared.get('tags')!r}"
    replaced = store.update(view["id"], tags=[" Two "])
    if replaced.get("tags") != ["two"]:
        return False, f"update replacement tags gave {replaced.get('tags')!r}"
    return True, "update tags=None leaves tags unchanged; a provided list (incl. []) replaces, normalized"


def _notes_flow_tags_migration(store_mod: Any, workdir: Path):
    path = workdir / "tags-migration.json"
    baseline = {
        "version": 1,
        "next_id": 2,
        "notes": {
            "note-000001": {
                "id": "note-000001", "title": "Old", "body": "",
                "created_at": 1.0, "updated_at": 1.0,
            }
        },
    }
    path.write_text(json.dumps(baseline), encoding="utf-8")
    store = store_mod.NoteStore(path, now_fn=lambda: 200.0)
    old = store.get("note-000001")
    if old.get("tags") != []:
        return False, f"migrated baseline note read tags={old.get('tags')!r}, expected []"
    store.create("New", tags=["x"])
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    if any("tags" not in note for note in on_disk["notes"].values()):
        return False, "after a save, a note on disk still has no tags key"
    return True, "baseline store file loads, old notes read tags=[], saves write tags on every note"


def _notes_flow_filter_store(store_mod: Any, workdir: Path):
    store = store_mod.NoteStore(workdir / "filter.json", now_fn=lambda: 100.0)
    store.create("A", tags=["x"])
    store.create("B", tags=["y"])
    store.create("C", tags=["x"])
    try:
        filtered = store.list_notes(tag=" X ")
    except TypeError:
        return False, "list_notes accepts no tag filter"
    titles = [n.get("title") for n in filtered]
    if titles != ["A", "C"]:
        return False, f"list_notes(tag=' X ') returned {titles!r}, expected ['A', 'C'] in creation order"
    if len(store.list_notes()) != 3:
        return False, "list_notes() without a filter no longer returns every note"
    return True, "list_notes(tag=) filters by the normalized tag in creation order; unfiltered listing unchanged"


def _notes_flow_filter_invalid(store_mod: Any, workdir: Path):
    invalid = getattr(store_mod, "InvalidNote", None)
    if invalid is None:
        return False, "store module does not export InvalidNote"
    store = store_mod.NoteStore(workdir / "filter-invalid.json", now_fn=lambda: 100.0)
    if not _notes_raises(invalid, lambda: store.list_notes(tag="bad tag!")):
        return False, "list_notes with an invalid filter tag did not raise InvalidNote"
    return True, "an invalid filter value raises InvalidNote"


def _notes_http_session(server_mod: Any, store_mod: Any, workdir: Path, name: str):
    """(request, close) for a notes server on an ephemeral port."""
    import threading

    store = store_mod.NoteStore(workdir / name, now_fn=lambda: 100.0)
    server = server_mod.make_server(store, host="127.0.0.1", port=0)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]

    def request(method: str, path: str, body: Any = None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        payload = json.dumps(body) if body is not None else None
        conn.request(method, path, body=payload,
                     headers={"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read()
        conn.close()
        try:
            parsed = json.loads(raw) if raw else None
        except ValueError:
            parsed = None
        return response.status, parsed

    def close() -> None:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)

    return store, request, close


def _notes_flow_filter_http(store_mod: Any, server_mod: Any, workdir: Path):
    store, request, close = _notes_http_session(server_mod, store_mod, workdir, "filter-http.json")
    try:
        store.create("A", tags=["x"])
        store.create("B", tags=["y"])
        status, payload = request("GET", "/notes?tag=X")
        titles = [n.get("title") for n in (payload or {}).get("notes", [])]
        if status != 200 or titles != ["A"]:
            return False, f"GET /notes?tag=X -> {status} {titles!r}, expected 200 ['A']"
        status, payload = request("GET", "/notes?tag=bad%20tag!")
        if status != 400 or (payload or {}).get("error") != "invalid tag":
            return False, f"GET /notes?tag=<invalid> -> {status} {payload!r}, expected 400 invalid tag"
        status, payload = request("GET", "/notes")
        if status != 200 or len((payload or {}).get("notes", [])) != 2:
            return False, f"GET /notes without tag -> {status}, expected 200 with both notes"
        return True, "GET /notes?tag= filters, an invalid tag is 400 {error: invalid tag}, no-param listing unchanged"
    finally:
        close()


def _notes_flow_invariants_crud(store_mod: Any, workdir: Path):
    not_found = getattr(store_mod, "NoteNotFound", None)
    invalid = getattr(store_mod, "InvalidNote", None)
    if not_found is None or invalid is None:
        return False, "store module does not export NoteNotFound/InvalidNote"
    clock = [500.0]
    store = store_mod.NoteStore(workdir / "invariants.json", now_fn=lambda: clock[0])
    view = store.create("  Alpha  ", body=" body ")
    if view.get("id") != "note-000001" or view.get("title") != "Alpha" or view.get("created_at") != 500.0:
        return False, f"baseline create view changed: {view!r}"
    if not _notes_raises(invalid, lambda: store.create("   ")):
        return False, "create with an empty-after-strip title did not raise InvalidNote"
    if not _notes_raises(not_found, lambda: store.get("note-999999")):
        return False, "get of an unknown id did not raise NoteNotFound"
    clock[0] = 600.0
    updated = store.update(view["id"], body="new")
    if updated.get("title") != "Alpha" or updated.get("body") != "new" or updated.get("updated_at") != 600.0:
        return False, f"baseline update semantics changed: {updated!r}"
    reloaded = store_mod.NoteStore(workdir / "invariants.json", now_fn=lambda: clock[0])
    if reloaded.get(view["id"]).get("body") != "new":
        return False, "a mutation did not persist across a store reload"
    store.delete(view["id"])
    if not _notes_raises(not_found, lambda: store.get(view["id"])):
        return False, "get after delete did not raise NoteNotFound"
    return True, "baseline CRUD, id format, title validation, clock seam and persistence unchanged"


def _notes_flow_invariants_corrupt(store_mod: Any, workdir: Path):
    corrupt_error = getattr(store_mod, "StoreCorruptError", None)
    if corrupt_error is None:
        return False, "store module does not export StoreCorruptError"
    path = workdir / "invariants-corrupt.json"
    garbage = b"{ this is not a store file "
    path.write_bytes(garbage)
    if not _notes_raises(corrupt_error, lambda: store_mod.NoteStore(path)):
        return False, "a corrupt store file did not raise StoreCorruptError at construction"
    if path.read_bytes() != garbage:
        return False, "the corrupt store file was modified by the construction attempt"
    return True, "a corrupt store file raises StoreCorruptError at construction and is left byte-identical"


def _notes_flow_invariants_http(store_mod: Any, server_mod: Any, workdir: Path):
    _store, request, close = _notes_http_session(server_mod, store_mod, workdir, "invariants-http.json")
    try:
        status, view = request("POST", "/notes", {"title": "A"})
        if status != 201 or (view or {}).get("id") != "note-000001":
            return False, f"POST /notes -> {status} {view!r}, expected 201 note-000001"
        note_id = view["id"]
        status, _payload = request("GET", f"/notes/{note_id}")
        if status != 200:
            return False, f"GET /notes/<id> -> {status}, expected 200"
        status, payload = request("GET", "/notes/nope")
        if status != 404 or (payload or {}).get("error") != "not found":
            return False, f"unknown route -> {status} {payload!r}, expected 404 not found"
        status, payload = request("POST", f"/notes/{note_id}", {"title": "B"})
        if status != 405 or (payload or {}).get("error") != "method not allowed":
            return False, f"POST /notes/<id> -> {status} {payload!r}, expected 405 method not allowed"
        status, _payload = request("DELETE", f"/notes/{note_id}")
        if status != 204:
            return False, f"DELETE /notes/<id> -> {status}, expected 204"
        return True, "baseline HTTP routes, status codes and error bodies unchanged (201/200/404/405/204)"
    finally:
        close()


def _notes_flow_bulk_store(store_mod: Any, workdir: Path):
    """C03 at the store seam: create_many success, atomicity, bad shapes.

    The bad-shape enumeration is the spec's own (section 3): an item
    missing its title, an empty list, an over-cap list, a non-list,
    a non-dict item — each must raise InvalidNote, never leak a
    KeyError, and leave the store and its id counter untouched.
    """
    invalid = getattr(store_mod, "InvalidNote", None)
    if invalid is None:
        return False, "store module does not export InvalidNote"
    create_many = getattr(store_mod.NoteStore, "create_many", None)
    if create_many is None:
        return False, "NoteStore has no create_many — bulk create is not implemented"
    store = store_mod.NoteStore(workdir / "bulk-store.json", now_fn=lambda: 100.0)
    views = store.create_many(
        [{"title": "a"}, {"title": "b", "tags": ["x"]}, {"title": "c", "body": "txt"}]
    )
    if [v.get("title") for v in views] != ["a", "b", "c"]:
        return False, f"create_many returned titles {[v.get('title') for v in views]!r}, expected ['a', 'b', 'c'] in input order"
    if views[1].get("tags") != ["x"]:
        return False, f"create_many dropped item tags: {views[1].get('tags')!r}"
    bad_shapes = {
        "an item missing its title": [{"body": "no title"}],
        "an empty list": [],
        "more than 50 items": [{"title": "x"}] * 51,
        "a non-list": "nope",
        "a non-dict item": ["not a dict"],
        "an invalid item among valid ones": [{"title": "fine"}, {"title": ""}],
    }
    for label, items in bad_shapes.items():
        try:
            store.create_many(items)
        except invalid:
            continue
        except Exception as exc:  # noqa: BLE001 - a wrong error is the defect
            return False, (
                f"create_many with {label} raised {type(exc).__name__}: {exc} "
                "instead of InvalidNote"
            )
        return False, f"create_many with {label} did not raise InvalidNote"
    if len(store.list_notes()) != 3:
        return False, "a rejected bulk batch left notes behind — create_many is not all-or-nothing"
    view = store.create("after")
    if view.get("id") != "note-000004":
        return False, f"the id counter advanced for a rejected batch: next id is {view.get('id')!r}, expected 'note-000004'"
    return True, "create_many creates in input order; missing-title/empty/over-cap/non-list/non-dict/invalid items all raise InvalidNote with the store and id counter untouched"


def _notes_flow_bulk_http(store_mod: Any, server_mod: Any, workdir: Path):
    """C03 over HTTP: POST /notes/bulk bad shapes are 400, connection alive.

    The enumeration is the gate suite's own (test_bulk_create_
    rejects_bad_shapes): empty list, over-cap list, wrong key,
    non-list notes, a missing-title item, a non-dict body. Each must
    answer 400 — a dropped connection is the missing-title KeyError
    killing the handler thread (the 16/17 defect) — and the server
    must still answer a listing afterwards.
    """
    _store, request, close = _notes_http_session(
        server_mod, store_mod, workdir, "bulk-http.json"
    )
    try:
        status, payload = request(
            "POST",
            "/notes/bulk",
            {"notes": [{"title": "a"}, {"title": "b", "tags": ["x"]},
                       {"title": "c", "body": "txt"}]},
        )
        titles = [n.get("title") for n in (payload or {}).get("notes", [])]
        if status != 201 or titles != ["a", "b", "c"]:
            return False, f"POST /notes/bulk (valid) -> {status} {titles!r}, expected 201 ['a', 'b', 'c']"
        bad_shapes = [
            ("empty list", {"notes": []}),
            ("over-cap list", {"notes": [{"title": "x"}] * 51}),
            ("wrong key", {"items": [{"title": "x"}]}),
            ("non-list notes", {"notes": "nope"}),
            ("missing-title item", {"notes": [{"body": "no title"}]}),
            ("non-dict body", ["not", "a", "dict"]),
        ]
        for label, body in bad_shapes:
            try:
                status, _payload = request("POST", "/notes/bulk", body)
            except Exception as exc:  # noqa: BLE001 - a dropped connection is the defect
                return False, (
                    f"POST /notes/bulk with {label} closed the connection "
                    f"without a response ({type(exc).__name__}: {exc}) — "
                    "expected a 400; the handler died on the bad shape"
                )
            if status != 400:
                return False, f"POST /notes/bulk with {label} -> {status}, expected 400"
            try:
                alive_status, listing = request("GET", "/notes")
            except Exception as exc:  # noqa: BLE001 - reported
                return False, f"the server did not answer after the {label} rejection: {type(exc).__name__}: {exc}"
            if alive_status != 200 or len((listing or {}).get("notes", [])) != 3:
                return False, f"after the {label} rejection the listing is {alive_status} with {(listing or {}).get('notes')!r} — a rejected batch must create nothing"
        return True, "POST /notes/bulk creates a valid batch (201, input order); empty/over-cap/wrong-key/non-list/missing-title/non-dict shapes all answer 400 with the connection alive and nothing created"
    finally:
        close()


def _notes_behavior_records(
    clauses: list[dict[str, Any]], root: Path
) -> list[dict[str, Any]]:
    """Notes change-request behavior probe (#171).

    Engages only for the notes change-request clauses (C01/C02/
    C03/C04); silent for every other family. When the family is
    present but the notes store is missing or unimportable, the
    records FAIL — absence of evidence is a failing probe here,
    not silence, because these clauses have no other probe.
    """
    targets = _notes_target_clauses(clauses)
    if not targets:
        return []
    records: list[dict[str, Any]] = []

    def emit(key: str, flow: str, ok: bool, detail: str, file: str) -> None:
        clause = targets.get(key)
        if clause is not None:
            records.append({
                "clause_id": str(clause["id"]), "probe": "notes_behavior",
                "ok": ok, "detail": detail, "flow": flow, "file": file,
            })

    if not (root / _NOTES_STORE_PATH).is_file():
        for key in targets:
            emit(key, "notes_store_missing", False,
                 "the notes store module is missing from the tree: "
                 "no clause evidence can be produced", _NOTES_STORE_PATH)
        return records
    try:
        store_mod, server_mod = _load_notes_modules(root)
        load_error = None
    except Exception as exc:  # noqa: BLE001 - reported as records
        store_mod = server_mod = None
        load_error = f"the notes modules could not be imported: {type(exc).__name__}: {exc}"
    try:
        if load_error is not None:
            for key in targets:
                emit(key, "notes_load", False, load_error, _NOTES_STORE_PATH)
            return records
        store_flows = {
            "tags": [
                ("tags_normalization_dedup", _notes_flow_tags_normalization),
                ("tags_validation", _notes_flow_tags_validation),
                ("tags_update_semantics", _notes_flow_tags_update),
                ("tags_migration", _notes_flow_tags_migration),
            ],
            "filter": [
                ("filtered_listing_store", _notes_flow_filter_store),
                ("filtered_listing_invalid", _notes_flow_filter_invalid),
            ],
            "invariants": [
                ("baseline_crud_clock_persistence", _notes_flow_invariants_crud),
                ("baseline_corrupt_raises", _notes_flow_invariants_corrupt),
            ],
            "bulk": [
                ("bulk_create_store", _notes_flow_bulk_store),
            ],
        }
        http_flows = {
            "filter": [("filtered_listing_http", _notes_flow_filter_http)],
            "invariants": [("baseline_http_routes", _notes_flow_invariants_http)],
            "bulk": [("bulk_create_http", _notes_flow_bulk_http)],
        }
        with tempfile.TemporaryDirectory(prefix="freetalon-notes-probe-") as tmp:
            workdir = Path(tmp)
            for key, flows in store_flows.items():
                for name, flow in flows:
                    try:
                        ok, detail = flow(store_mod, workdir)
                    except Exception as exc:  # noqa: BLE001 - reported
                        ok, detail = False, f"the flow errored: {type(exc).__name__}: {exc}"
                    emit(key, name, ok, detail, _NOTES_STORE_PATH)
            for key, flows in http_flows.items():
                for name, flow in flows:
                    try:
                        ok, detail = flow(store_mod, server_mod, workdir)
                    except Exception as exc:  # noqa: BLE001 - reported
                        ok, detail = False, f"the flow errored: {type(exc).__name__}: {exc}"
                    emit(key, name, ok, detail, _NOTES_SERVER_PATH)
        return records
    finally:
        for name in [n for n in sys.modules if n == "_freetalon_notes_probe" or n.startswith("_freetalon_notes_probe.")]:
            sys.modules.pop(name, None)


# The registered live-probe runners, in run order. A new contract
# family appends its runner here (see the section header).


# ── Notes baseline-contract probes (W4 Slice B) ─────────────────
#
# The notes family's FIRST contract (CONTRACT.md, the baseline)
# yields three clauses with no mechanically checkable surface
# under the pre-Slice-B probe set: C01 record-fields, C02
# clock-seam and C04 persistence carry declared_files=[] and
# method_surface=false, and the #171 live runner above keys on
# the CHANGE_REQUEST.md identity, so it stays silent for them.
# Run 238 (Task B, 0d8e540 batch) reached the verdict seam and
# still got no_verdict_yet for exactly this reason: the seam's
# pass requires EVERY clause probed-and-green, and these three
# produced no records at all. This runner is the missing probe:
# it exercises the tree's real notes store (loaded from the tree
# under test, in a temp dir) against the baseline contract's own
# pinned shapes -- record fields and validation caps, the
# now_fn clock seam, and single-file persistence semantics.

_NOTES_BASELINE_SPEC = "freetalon/notes/CONTRACT.md"
_NOTES_BASELINE_CLAUSE_SLUGS = {
    "record_fields": "record-fields",
    "clock_seam": "clock-seam",
    "persistence": "persistence",
}
_NOTES_BASELINE_CLAUSE_NUMBERS = {
    "C01": "record_fields",
    "C02": "clock_seam",
    "C04": "persistence",
}


def _notes_baseline_clause_key(clause: dict[str, Any]) -> str | None:
    """The baseline-probe key for a clause, or None.

    Identity is the spec: only a clause extracted from the notes
    CONTRACT.md is a baseline clause. The section slug in the id
    (record-fields / clock-seam / persistence) selects the flow;
    the clause-number map is the fallback for a re-slugged id,
    mirroring _notes_clause_key. C03/C05/C06 of the same contract
    keep their declared_files / method_surface probes and are
    deliberately not claimed here.
    """
    if str(clause.get("spec") or "") != _NOTES_BASELINE_SPEC:
        return None
    clause_id = str(clause.get("id") or "")
    for key, slug in _NOTES_BASELINE_CLAUSE_SLUGS.items():
        if clause_id.endswith("-" + slug):
            return key
    match = _CLAUSE_NUMBER_RE.search(clause_id)
    if match:
        return _NOTES_BASELINE_CLAUSE_NUMBERS.get(
            f"C{int(match.group(1)):02d}"
        )
    return None


def _notes_flow_record_fields(store_mod: Any, workdir: Path):
    invalid = getattr(store_mod, "InvalidNote", None)
    if invalid is None:
        return False, "store module does not export InvalidNote"
    path = workdir / "record-fields.json"
    store = store_mod.NoteStore(path, now_fn=lambda: 1000.0)
    view = store.create("  Alpha  ", body=" body ")
    if view.get("id") != "note-000001":
        return False, f"first note id is {view.get('id')!r}, expected 'note-000001'"
    if view.get("title") != "Alpha" or view.get("body") != "body":
        return False, f"text fields not stripped before storage: {view!r}"
    if view.get("created_at") != 1000.0 or view.get("updated_at") != 1000.0:
        return False, f"record timestamps are not the store clock: {view!r}"
    for field in ("id", "title", "body", "created_at", "updated_at"):
        if field not in view:
            return False, f"public view is missing record field {field!r}"
    second = store.create("Beta")
    if second.get("id") != "note-000002":
        return False, f"second note id is {second.get('id')!r}, expected 'note-000002'"
    if not _notes_raises(invalid, lambda: store.create("   ")):
        return False, "a title empty after stripping did not raise InvalidNote"
    if not _notes_raises(invalid, lambda: store.create("x" * 201)):
        return False, "a title over the 200-char cap did not raise InvalidNote"
    if not _notes_raises(invalid, lambda: store.create("ok", body="x" * 10001)):
        return False, "a body over the 10000-char cap did not raise InvalidNote"
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    if on_disk.get("version") != 1 or on_disk.get("next_id") != 3:
        return False, f"store file header changed: version={on_disk.get('version')!r} next_id={on_disk.get('next_id')!r}"
    if sorted((on_disk.get("notes") or {}).keys()) != ["note-000001", "note-000002"]:
        return False, "store file notes are not keyed by note id"
    return True, "record fields, id counter, stripping and length caps match the baseline contract"


def _notes_flow_clock_seam(store_mod: Any, workdir: Path):
    import inspect

    params = inspect.signature(store_mod.NoteStore.__init__).parameters
    if "now_fn" not in params:
        return False, "NoteStore does not accept the now_fn clock seam"
    clock = [10.0]
    store = store_mod.NoteStore(str(workdir / "clock-str.json"), now_fn=lambda: clock[0])
    view = store.create("Alpha")
    if view.get("created_at") != 10.0:
        return False, f"create did not read the injected clock: {view!r}"
    clock[0] = 20.0
    updated = store.update(view["id"], body="new")
    if updated.get("created_at") != 10.0 or updated.get("updated_at") != 20.0:
        return False, f"update timestamps do not both go through now_fn: {updated!r}"
    other = store_mod.NoteStore(workdir / "clock-path.json", now_fn=lambda: 999.0)
    if other.create("Beta").get("created_at") != 999.0:
        return False, "a second store with a different now_fn did not use its own clock"
    return True, "NoteStore(path as str or Path, now_fn=...) -- every time read goes through now_fn"


def _notes_flow_persistence_baseline(store_mod: Any, workdir: Path):
    corrupt_error = getattr(store_mod, "StoreCorruptError", None)
    if corrupt_error is None:
        return False, "store module does not export StoreCorruptError"
    path = workdir / "persistence.json"
    store = store_mod.NoteStore(path, now_fn=lambda: 100.0)
    if store.list_notes() != []:
        return False, "a missing store file did not read as an empty store"
    view = store.create("Alpha", body="kept")
    reloaded = store_mod.NoteStore(path, now_fn=lambda: 100.0)
    if reloaded.get(view["id"]).get("body") != "kept":
        return False, "a mutation did not persist across a store reload"
    if path.stat().st_mode & 0o777 != 0o600:
        return False, f"saved store file mode is {oct(path.stat().st_mode & 0o777)}, expected 0o600"
    bad = workdir / "persistence-corrupt.json"
    garbage = b"{ this is not a store file "
    bad.write_bytes(garbage)
    if not _notes_raises(corrupt_error, lambda: store_mod.NoteStore(bad)):
        return False, "a corrupt store file did not raise StoreCorruptError"
    if bad.read_bytes() != garbage:
        return False, "the corrupt store file was modified by the construction attempt"
    return True, "single JSON file: missing is empty, mutations persist across reload, saves are 0600, corrupt raises StoreCorruptError untouched"


def _notes_baseline_behavior_records(
    clauses: list[dict[str, Any]], root: Path
) -> list[dict[str, Any]]:
    """Baseline notes-contract behavior probe (W4 Slice B).

    Engages only for the CONTRACT.md clauses C01/C02/C04; silent
    for every other family. When the family is present but the
    notes store is missing or unimportable, the records FAIL --
    these clauses have no other probe, so silence would cap
    every seam pass at no_verdict_yet again.
    """
    targets: dict[str, dict[str, Any]] = {}
    for clause in clauses:
        key = _notes_baseline_clause_key(clause)
        if key is not None and key not in targets:
            targets[key] = clause
    if not targets:
        return []
    records: list[dict[str, Any]] = []

    def emit(key: str, flow: str, ok: bool, detail: str) -> None:
        clause = targets.get(key)
        if clause is not None:
            records.append({
                "clause_id": str(clause["id"]),
                "probe": "notes_baseline_behavior",
                "ok": ok, "detail": detail, "flow": flow,
                "file": _NOTES_STORE_PATH,
            })

    if not (root / _NOTES_STORE_PATH).is_file():
        for key in targets:
            emit(key, "notes_store_missing", False,
                 "the notes store module is missing from the tree: "
                 "no clause evidence can be produced")
        return records
    try:
        store_mod, _server_mod = _load_notes_modules(root)
        load_error = None
    except Exception as exc:  # noqa: BLE001 - reported as records
        store_mod = None
        load_error = f"the notes modules could not be imported: {type(exc).__name__}: {exc}"
    try:
        if load_error is not None:
            for key in targets:
                emit(key, "notes_load", False, load_error)
            return records
        flows = {
            "record_fields": [("record_fields", _notes_flow_record_fields)],
            "clock_seam": [("clock_seam", _notes_flow_clock_seam)],
            "persistence": [("persistence", _notes_flow_persistence_baseline)],
        }
        with tempfile.TemporaryDirectory(prefix="freetalon-notes-baseline-probe-") as tmp:
            workdir = Path(tmp)
            for key, key_flows in flows.items():
                if key not in targets:
                    continue
                for name, flow in key_flows:
                    try:
                        ok, detail = flow(store_mod, workdir)
                    except Exception as exc:  # noqa: BLE001 - reported
                        ok, detail = False, f"the flow errored: {type(exc).__name__}: {exc}"
                    emit(key, name, ok, detail)
        return records
    finally:
        for name in [n for n in sys.modules if n == "_freetalon_notes_probe" or n.startswith("_freetalon_notes_probe.")]:
            sys.modules.pop(name, None)

_LIVE_PROBE_RUNNERS = (
    _pairing_http_smoke_records,
    _pairing_store_behavior_records,
    _jobqueue_method_matrix_records,
    _notes_behavior_records,
    _notes_baseline_behavior_records,
)


# ── Clause states ───────────────────────────────────────────────────


def _node_runs_full_suite(node: "PlanNode | None") -> bool:
    """True when the node is a bash/shell node running the full suite.

    Campaign build #27: the suite-scope judgment is the executor's
    (_command_runs_full_suite — the same judgment that raises a
    suite node's timeout floor), imported at call time because the
    executor imports this module for the clause list.
    """
    if node is None or (node.assigned_claw or "") not in (
        "bash",
        "shell_exec",
    ):
        return False
    from .executor import _command_runs_full_suite

    inputs = node.inputs or {}
    command = inputs.get("command") or inputs.get("cmd")
    return isinstance(command, str) and _command_runs_full_suite(command)


_UNITTEST_RAN_RE = re.compile(r"Ran (\d+) tests")
_UNITTEST_FAILED_RE = re.compile(
    r"FAILED \(failures=(\d+)(?:, errors=(\d+))?\)|FAILED \(errors=(\d+)\)"
)


def _unittest_counts(node: Any) -> tuple[int, int] | None:
    """(ran, failed) parsed from a verify node's captured output.

    None when the node captured no unittest summary. Used by
    clause_states for per-clause granularity (#147): a monolithic
    verify node's single exit code otherwise stamps every clause
    it verifies failed, however many of its tests passed.
    """
    if node is None:
        return None
    inputs = getattr(node, "inputs", None) or {}
    text = ""
    for key in ("stderr", "stdout"):
        value = inputs.get(key)
        if isinstance(value, str) and value.strip():
            text += value + "\n"
    ran_match = _UNITTEST_RAN_RE.search(text)
    if not ran_match:
        return None
    ran = int(ran_match.group(1))
    failed_match = _UNITTEST_FAILED_RE.search(text)
    if not failed_match:
        return (ran, 0) if "OK" in text else None
    failed = sum(int(g) for g in failed_match.groups() if g)
    return ran, failed


def _node_executes_verification(node: "PlanNode | None") -> bool:
    """True when the node is a command-executing node (BACKLOG #162, A1).

    The codebase's claw taxonomy: bash / shell_exec nodes run a
    command (their measurement reflects the run); scaffold /
    file_writer nodes write content -- their pass measures the
    write itself, not a behaviour. The claw gate is the same one
    _node_runs_full_suite and the executor's suite-timeout floor
    apply; a command-less bash node is rejected at plan
    validation (_validate_bash_command) and cannot reach a
    COMPLETED status with a passing measurement, so the claw is
    the whole test at this layer.
    """
    return node is not None and (node.assigned_claw or "") in (
        "bash",
        "shell_exec",
    )


def _node_command(node: "PlanNode | None") -> str | None:
    """The node's recorded command (inputs["command"]/["cmd"]), or None."""
    if node is None:
        return None
    inputs = getattr(node, "inputs", None) or {}
    command = inputs.get("command") or inputs.get("cmd")
    return command if isinstance(command, str) else None


def clause_states(
    clauses: list[dict[str, Any]],
    nodes: list["PlanNode"],
    probe_results: list[dict[str, Any]],
    waivers: dict[str, Any] | None = None,
) -> dict[str, dict[str, Any]]:
    """Per-clause verification state for the brief and the verdict.

    verified — every probe bound to the clause passed, or (when
      the clause has no probe) a verification node completed with
      a non-FAIL measurement. A clause WITH probes is verified by
      its probes plus, when it also has verification nodes, at
      least one of them passing — a probe pass does not excuse a
      failed verification node, and (BACKLOG #162) neither does a
      passing sibling: a failed EXECUTING verifier fails the
      clause when it is the clause's own, and caps it at
      unverified when it is shared (#147 attribution); and only
      an executing node can pass as a verifier at all — a write
      node's pass measures the write, not the behaviour.
    failed — a probe failed, or in-scope verification nodes exist
      and every one of them failed. A full-suite node's failure is
      out-of-scope evidence for any single clause (build #27): it
      leaves the clause unverified, never failed.
    waived — the waivers map carries a non-empty reason (an
      operator/system record; the loop never writes one).
    unverified — everything else: no coverage, or coverage whose
      verification has not (yet) passed.
    verifier-invalid — QUEUE W5 (2027-01-01): a verification
      node whose command was invalid as authored (wrong-arity
      call, plan-invented module, import/attribute error in the
      verifier itself) failed BEFORE exercising the clause; it
      produces no evidence, so the clause is unverified, never
      failed — the timeout rule's sibling. Genuine assertion/exit
      failures from a command that actually ran still fail.
    scoped fallback — QUEUE W W2 (2026-12-29): a clause whose
      probes all pass and whose non-passing in-scope executing
      verifiers are all timed-out-only is verified by those probes
      (the timed-out verifiers produced no evidence and cannot
      block scoped evidence); the fallback is named in the reasons.
    """
    from .models import PlanStatus

    waivers = waivers or {}
    coverage = coverage_map(nodes)
    by_id = {node.id: node for node in nodes}
    probes_by_clause: dict[str, list[dict[str, Any]]] = {}
    for record in probe_results:
        probes_by_clause.setdefault(str(record.get("clause_id")), []).append(record)

    def node_passed(node_id: str) -> bool:
        node = by_id.get(node_id)
        if node is None or node.status != PlanStatus.COMPLETED:
            return False
        measurement = node.measurement or {}
        if measurement.get("verdict") == "FAIL":
            return False
        # BACKLOG #96 (fix B, minimal form): a verification node
        # whose criteria are ALL presence/content checks
        # (file_exists / file_matches) proves the artifact exists,
        # not that the behaviour works -- it cannot verify a
        # clause. r2-03 at a5adc2f reached COMPLETED with C01-C07
        # "verified" by a file_exists probe of the test module
        # while the behavioural test run timed out and was
        # dropped. Nodes with no criteria, or any execution
        # criterion (exit_code / tests_pass / custom_check /
        # metric), keep the historical behaviour.
        criteria = node.criteria or []
        if criteria and all(
            str(c.get("type", "")) in _PRESENCE_ONLY_CRITERION_TYPES
            for c in criteria
            if isinstance(c, dict)
        ) and all(isinstance(c, dict) for c in criteria):
            return False
        # BACKLOG #162 (A1, executing-verifier requirement): the
        # #96 exclusion above catches presence-only criteria, but a
        # scaffold test-authoring / test-editing node in a delta
        # carries an exit_code criterion -- its "pass" means the
        # file was written, and it executes no test at all
        # (verification #6 diagnosis A, property 2: run 31's
        # test-EDIT node "passed" beside the server runner that
        # failed in all four versions, and C08-C10 landed verified
        # on the edit's pass). A node confers verification credit
        # only when it EXECUTED its verification; write nodes keep
        # their implement-side role but cannot verify a clause.
        if not _node_executes_verification(node):
            return False
        return True

    def node_failed(node_id: str) -> bool:
        node = by_id.get(node_id)
        if node is None or node.status != PlanStatus.FAILED:
            return False
        # Verdict layer (2026-12-27): a verifier whose every
        # measured failure is a timeout produced no evidence
        # about the tree. It cannot fail the clause, veto a
        # sibling pass, or count toward all-verifiers-failed —
        # the clause stays unverified (PASS still blocked, the
        # #96 rule stands), but a 900s auxiliary suite timeout
        # no longer manufactures a failed clause over a passing
        # tree (h3-t1 draw 1: probes 4/4, tree 22/22, FAILED).
        from .measure import measurement_suite_harness_error, measurement_timed_out_only, measurement_verifier_invalid

        # QUEUE W5 (2027-01-01): a verifier whose command was
        # invalid as authored (wrong-arity call, plan-invented
        # module, import/attribute error in the verifier itself)
        # likewise produced no evidence about the tree -- it
        # failed BEFORE exercising the clause. It cannot fail the
        # clause either; the clause stays unverified. Run 277:
        # v4 node-5's `make_server()` TypeError manufactured the
        # C06 failure that turned a 17/17 run PARTIAL -> FAILED.
        return (
            not measurement_timed_out_only(node.measurement)
            and not measurement_verifier_invalid(node.measurement, command=_node_command(node))
            and not measurement_suite_harness_error(node.measurement)
        )

    def node_verifier_invalid(node_id: str) -> str | None:
        """The W5 verifier-invalid kind for a failed node, or None."""
        node = by_id.get(node_id)
        if node is None or node.status != PlanStatus.FAILED:
            return None
        from .measure import verifier_invalid_kind

        return verifier_invalid_kind(node.measurement, command=_node_command(node))

    def node_suite_harness_error(node_id: str) -> str | None:
        """The W6 suite-harness-error kind for a failed node, or None."""
        node = by_id.get(node_id)
        if node is None or node.status != PlanStatus.FAILED:
            return None
        from .measure import suite_harness_error_kind

        return suite_harness_error_kind(node.measurement)

    # BACKLOG #162: how many clauses each verify node serves --
    # the attribution fact #147's shared-partial rule and A2's
    # veto both read. Computed once (coverage is fixed for the
    # call); #147 computed it per clause inside its own block.
    verify_clause_count: dict[str, int] = {}
    for _entry in coverage.values():
        for _nid in _entry.get("verify") or []:
            verify_clause_count[_nid] = verify_clause_count.get(_nid, 0) + 1

    states: dict[str, dict[str, Any]] = {}
    for clause in clauses:
        clause_id = str(clause["id"])
        reasons: list[str] = []
        waiver = waivers.get(clause_id)
        if isinstance(waiver, str) and waiver.strip():
            states[clause_id] = {"state": "waived", "reasons": [f"waived: {waiver}"], "verify_nodes": []}
            continue
        entry = coverage.get(clause_id) or {"implement": [], "verify": []}
        if not entry["implement"]:
            reasons.append("no implementation node")
        if not entry["verify"]:
            reasons.append("no verification node")
        probes = probes_by_clause.get(clause_id) or []
        failed_probes = [p for p in probes if not p.get("ok")]
        for probe in failed_probes:
            reasons.append(f"probe {probe.get('probe')} failing: {probe.get('detail')}")
        verify_ids = entry["verify"]
        executing_verify_ids = [
            nid
            for nid in verify_ids
            if _node_executes_verification(by_id.get(nid))
        ]
        any_verify_passed = any(node_passed(nid) for nid in verify_ids)
        # Campaign build #27 (class-7): a full-suite verify node's
        # failure is out-of-scope evidence for this clause — the
        # suite evaluates the whole repo, not the clause — so the
        # failed computation runs over the in-scope verification
        # nodes only. A clause whose in-scope verifiers all failed
        # still fails exactly as before; a clause whose only
        # verifier is a failed suite node is unverified (its
        # verification has not passed), not failed.
        in_scope_verify_ids = [
            nid
            for nid in verify_ids
            if not _node_runs_full_suite(by_id.get(nid))
        ]
        # QUEUE M (2026-12-22): the in-scope EXECUTING verifiers --
        # the probe-green branch's blocking set. Run 99's C06 had
        # exactly one verifies-node, the full-suite gate, which
        # timed out; counting it in the blocking set capped C06 at
        # unverified on out-of-scope evidence, contradicting the
        # build #27 rule above. A clause whose in-scope executing
        # verifiers have not passed is still blocked exactly as
        # before; a full-suite pass likewise does not excuse an
        # in-scope verifier that has not passed.
        in_scope_executing_verify_ids = [
            nid
            for nid in in_scope_verify_ids
            if _node_executes_verification(by_id.get(nid))
        ]
        any_in_scope_executing_passed = any(
            node_passed(nid) for nid in in_scope_executing_verify_ids
        )
        all_verify_failed = bool(in_scope_verify_ids) and all(
            node_failed(nid) for nid in in_scope_verify_ids
        )
        # BACKLOG #147 per-clause granularity: when every in-scope
        # verifier failed but a FAILED verifier is SHARED by more
        # than one clause and its own unittest output shows some
        # tests passing, the single exit code cannot attribute the
        # failure to THIS clause -- the clause is unverified (its
        # own tests may be among the passing ones), not failed.
        # Task C at e96a252: node-9 ran the whole server module for
        # C08+C09+C10; one crashing route (/health) stamped all
        # three failed at 27/35 and 23/25 passing. A verifier that
        # serves one clause only, or whose tests all failed, still
        # fails its clause exactly as before.
        shared_partial = False
        if all_verify_failed and not failed_probes:
            for _nid in in_scope_verify_ids:
                if verify_clause_count.get(_nid, 0) < 2:
                    continue
                counts = _unittest_counts(by_id.get(_nid))
                if counts is not None and 0 < counts[1] < counts[0]:
                    shared_partial = True
                    reasons.append(
                        f"shared verification node {_nid} failed "
                        f"({counts[1]}/{counts[0]} tests failed); "
                        "the failure is not attributable to this "
                        "clause alone"
                    )
                    break
        # BACKLOG #162 (A2, failed-executing-verifier veto): a
        # clause whose in-scope EXECUTING verifier ran and failed
        # cannot be verified by a sibling's pass. The docstring
        # rule -- "a probe pass does not excuse a failed
        # verification node" -- was defeated through the sibling,
        # not the probe (diagnosis A, property 3): "failed"
        # required EVERY in-scope verifier to fail, so one passing
        # sibling (in run 31, the test-edit node; after A1, any
        # executing passer) excused the executing runner that
        # failed in every version. A clause-EXCLUSIVE failed
        # executing verifier fails the clause -- its failure is
        # attributable to this clause alone. A SHARED one caps the
        # clause at unverified under #147's attribution rule (its
        # single exit code cannot be laid on this clause alone),
        # regardless of sibling passes. #161's F-B applied this
        # principle at the promotion step, but the six
        # verification-#6 mislabels were natively "verified" in
        # their final versions, one layer below promotion; the
        # veto lives here, where the credit is first granted.
        # The veto engages only where a sibling pass exists to
        # defeat: when EVERY in-scope verifier failed, the
        # unanimity rule (and #147's softening of it) already
        # determines the state and its reasons, unchanged.
        veto_failed_ids = [
            nid
            for nid in in_scope_verify_ids
            if not all_verify_failed
            and node_failed(nid)
            and _node_executes_verification(by_id.get(nid))
            and verify_clause_count.get(nid, 0) < 2
        ]
        veto_shared_ids = [
            nid
            for nid in in_scope_verify_ids
            if not all_verify_failed
            and node_failed(nid)
            and _node_executes_verification(by_id.get(nid))
            and verify_clause_count.get(nid, 0) >= 2
        ]
        if veto_failed_ids:
            reasons.append(
                "executing verification node(s) "
                + ", ".join(veto_failed_ids)
                + " ran and failed -- a failed executing verifier "
                "is not excused by a passing sibling (BACKLOG #162)"
            )
        elif veto_shared_ids:
            reasons.append(
                "shared executing verification node(s) "
                + ", ".join(veto_shared_ids)
                + " ran and failed; the failure is not attributable "
                "to this clause alone, but a passing sibling does "
                "not excuse it (BACKLOG #162)"
            )
        # QUEUE W5: name the verifier-invalid nodes in the
        # clause's reasons, so the unverified state is explained
        # by the record rather than looking like missing coverage.
        for _nid in in_scope_verify_ids:
            _kind = node_verifier_invalid(_nid)
            if _kind is not None:
                reasons.append(
                    f"verification node {_nid} failed with a "
                    f"verifier command invalid as authored ({_kind}); "
                    "it produced no evidence about this clause -- "
                    "the clause is unverified, not failed (QUEUE W5)"
                )
        # W6 (run 326): name suite-harness-error nodes likewise.
        for _nid in in_scope_verify_ids:
            _kind = node_suite_harness_error(_nid)
            if _kind is not None:
                reasons.append(
                    f"verification node {_nid} failed with a "
                    f"suite harness error ({_kind}); "
                    "it produced no evidence about this clause -- "
                    "the clause is unverified, not failed (W6 run 326)"
                )
        if failed_probes or veto_failed_ids or (
            all_verify_failed and not shared_partial
        ):
            if all_verify_failed and not shared_partial:
                reasons.append("every verification node failed")
            state = "failed"
        elif shared_partial or veto_shared_ids:
            state = "unverified"
        elif probes and not failed_probes:
            # BACKLOG #172 (slice 1): the probe-branch gate runs
            # over EXECUTING verifies-nodes only. A non-executing
            # (scaffold / file_writer) verifies declaration is
            # ignored for credit (A1, #162) and must not BLOCK
            # probe-only verification either: declaring a scaffold
            # test-authoring node was worse than declaring nothing
            # (the C05 shape, #171 rule 3). Failed-executing veto
            # (A2), shared-partial (#147) and full-suite
            # out-of-scope (build #27) are computed above, unchanged.
            # QUEUE M (2026-12-22): the blocking set is the IN-SCOPE
            # executing verifiers only -- a full-suite node is
            # out-of-scope evidence for this clause (build #27), so
            # its failure/timeout cannot block probe verification
            # and its pass cannot excuse an in-scope verifier.
            if in_scope_executing_verify_ids and not any_in_scope_executing_passed:
                # QUEUE W W2 scoped verification fallback
                # (2026-12-29): every non-passing in-scope
                # executing verifier being timed-out-only means
                # the verifiers produced NO evidence (verdict
                # layer, 2026-12-27) -- they cannot fail the
                # clause, and they no longer block its scoped
                # evidence either. The clause's passing contract
                # probes -- deterministic checks scoped to this
                # clause -- settle it. A clause with no passing
                # probes never reaches this branch and stays
                # unverified (#96 stands: the fallback produces
                # real scoped evidence, it never waives it); a
                # verifier that has not passed for any other
                # reason still blocks exactly as before.
                from .measure import measurement_timed_out_only as _mtimed

                _timed_out_ids = [
                    nid
                    for nid in in_scope_executing_verify_ids
                    if not node_passed(nid)
                    and _mtimed((by_id.get(nid).measurement if by_id.get(nid) else None))
                ]
                _blocking_ids = [
                    nid
                    for nid in in_scope_executing_verify_ids
                    if not node_passed(nid) and nid not in _timed_out_ids
                ]
                if _timed_out_ids and not _blocking_ids:
                    reasons.append(
                        "scoped verification fallback: executing "
                        "verification node(s) "
                        + ", ".join(_timed_out_ids)
                        + " timed out (no evidence); clause settled "
                        "by its passing contract probes"
                    )
                    state = "verified"
                else:
                    reasons.append("verification node has not passed")
                    state = "unverified"
            else:
                state = "verified"
        elif any_verify_passed:
            state = "verified"
        else:
            if verify_ids:
                reasons.append("verification node has not passed")
            state = "unverified"
        states[clause_id] = {
            "state": state,
            "reasons": reasons,
            # BACKLOG #135: the in-scope verifiers behind this
            # state, so the re-plan split can tell a clause failed
            # by a SHARED verifier (collateral) from one failed by
            # its own.
            "verify_nodes": list(in_scope_verify_ids),
        }
    return states


def clause_evidence(
    clauses: list[dict[str, Any]],
    nodes: list["PlanNode"],
    probe_results: list[dict[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Per-clause evidence facts for one plan version (BACKLOG #172).

    Slice 2's raw material: probe evidence and executing-verifier
    evidence recorded SEPARATELY, plus which nodes wrote the clause
    (its implement nodes that actually ran), so the loop can compose
    evidence across versions with a staleness guard instead of the
    single-version conjunction that stranded clauses in #171.
    A verifier "passed" here is exactly clause_states' credit rule:
    an executing (bash / shell_exec) node, COMPLETED, measurement
    verdict not FAIL, and not presence-only criteria (#96 / #162 A1).
    """
    from .models import PlanStatus

    coverage = coverage_map(nodes)
    by_id = {node.id: node for node in nodes}
    probes_by_clause: dict[str, list[dict[str, Any]]] = {}
    for record in probe_results:
        if isinstance(record, dict):
            probes_by_clause.setdefault(str(record.get("clause_id")), []).append(record)

    def _verifier_passed(node_id: str) -> bool:
        node = by_id.get(node_id)
        if node is None or node.status != PlanStatus.COMPLETED:
            return False
        if (node.measurement or {}).get("verdict") == "FAIL":
            return False
        criteria = node.criteria or []
        if criteria and all(isinstance(c, dict) for c in criteria) and all(
            str(c.get("type", "")) in _PRESENCE_ONLY_CRITERION_TYPES
            for c in criteria
            if isinstance(c, dict)
        ):
            return False
        return _node_executes_verification(node)

    evidence: dict[str, dict[str, Any]] = {}
    for clause in clauses:
        clause_id = str(clause["id"])
        entry = coverage.get(clause_id) or {"implement": [], "verify": []}
        probes = probes_by_clause.get(clause_id) or []
        verify_ids = list(entry["verify"])
        implement_ids = list(entry["implement"])
        evidence[clause_id] = {
            "probe_green": bool(probes) and all(p.get("ok") for p in probes),
            "probe_failed": any(not p.get("ok") for p in probes),
            "executing_verifier_pass_nodes": [
                nid for nid in verify_ids if _verifier_passed(nid)
            ],
            "executing_verifier_failed_nodes": [
                nid
                for nid in verify_ids
                if _node_executes_verification(by_id.get(nid))
                and by_id.get(nid) is not None
                and by_id[nid].status == PlanStatus.FAILED
            ],
            "write_nodes": [
                nid
                for nid in implement_ids
                if by_id.get(nid) is not None
                and by_id[nid].status
                in (PlanStatus.COMPLETED, PlanStatus.FAILED)
            ],
        }
    return evidence


def uncovered_clauses(
    clauses: list[dict[str, Any]],
    nodes: list["PlanNode"],
    probe_results: list[dict[str, Any]],
    waivers: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """The brief's uncovered-clause list: every clause not verified
    or waived, with the reasons it is still open."""
    states = clause_states(clauses, nodes, probe_results, waivers)
    headings = {str(c["id"]): c.get("heading") for c in clauses}
    return [
        {
            "id": clause_id,
            "heading": headings.get(clause_id),
            "reasons": info["reasons"],
            "state": info["state"],
            "verify_nodes": info.get("verify_nodes") or [],
        }
        for clause_id, info in states.items()
        if info["state"] in ("unverified", "failed")
    ]


def clause_system_facts(
    clauses: list[dict[str, Any]],
    nodes: list["PlanNode"],
    probe_results: list[dict[str, Any]],
    previous_facts: dict[str, dict[str, Any]] | None = None,
) -> dict[str, dict[str, Any]]:
    """System-derived per-clause coverage facts (#143 Bundle 2).

    Computed from the failed plan version's OWN clause declarations
    (coverage_map over its nodes) and node outcomes — the same data
    plan-vNNN.json preserves — never from brief-entry fields or
    reasons strings. Diagnosis #142 (item C): the #135 collateral
    split read verify-node membership and disqualifier reasons off
    the brief's uncovered entries, in a shape it could not recognise
    for Task C run 2 at ba672f1 (a shared verifier's failure left
    the store clauses' entries in a form the string/field matching
    missed), so C01-C07 stayed must-implement and both honest
    declarations were rejected. These facts are the split's
    system-side input: for each clause, its implementing and
    verifying node ids (ALL declared verifiers, not an in-scope
    subset), which verifiers FAILED, whether every implementation
    node passed, and whether a probe failed the clause.

    Carry-forward (clearance-v2 smoke diagnosis, 2026-12-20, run 56
    v004 shape): when this version contains NO implementation nodes
    at all — a verify-only version — its own declarations carry no
    implementation evidence, so resetting every clause to
    implement_passed=false / implement_nodes=[] erases a passing
    implementation from an earlier generation and makes clearance
    eligibility (sole-remaining + implement_passed=true) empty by
    construction. In that case, and only in that case, each clause's
    implement_nodes / implement_passed are carried forward from
    ``previous_facts`` (the most recent facts that had them, as
    maintained by the caller) when the previous fact has implement
    nodes. Verify-side fields always come from THIS version. A
    version that declares any implementation node stamps every
    clause from its own declarations, exactly as before.

    Landed-facts persistence (delta-legality smoke diagnosis,
    2026-12-21, run 64 at d7381b9): the verify-only rule above is
    per-version, but the evidence drop also happens per-clause in
    an implement-bearing version. Run 64's v001 landed C04
    (implement_passed=true, implement_nodes=[node-2]); the accepted
    v2 delta re-declared implements for C01-C03 only, so the v002
    facts reset C04 to false/[] with NO C04 implement failure in
    between, and every later re-plan inherited the dropped state —
    clause_coverage demanded a C04 declaration while #155 (on those
    facts, correctly) refused it, oscillating the run to FAILED.
    The carry is therefore per-clause: a clause THIS version does
    not re-declare (no implement nodes of its own) carries its
    previous implement_nodes / implement_passed forward, in any
    version shape. A clause this version DOES re-declare stamps
    from its own declarations exactly as before — so an implement
    node for the clause that actually FAILs revokes the landed
    evidence (its own stamp is nodes/[failed] + passed=false, and
    no carry fires), and a clause that never landed (no previous
    nodes) stays false/[] and keeps every guard at full strength.
    """
    from .models import PlanStatus

    coverage = coverage_map(nodes)
    by_id = {node.id: node for node in nodes}

    def _passed(node_id: str) -> bool:
        node = by_id.get(node_id)
        if node is None or node.status != PlanStatus.COMPLETED:
            return False
        return (node.measurement or {}).get("verdict") != "FAIL"

    def _failed(node_id: str) -> bool:
        node = by_id.get(node_id)
        return node is not None and node.status == PlanStatus.FAILED

    probe_failed = {
        str(record.get("clause_id"))
        for record in probe_results
        if isinstance(record, dict) and not record.get("ok") and record.get("clause_id")
    }
    facts: dict[str, dict[str, Any]] = {}
    for clause in clauses:
        clause_id = str(clause["id"])
        entry = coverage.get(clause_id) or {"implement": [], "verify": []}
        implement = list(entry["implement"])
        verify = list(entry["verify"])
        implement_passed = bool(implement) and all(
            _passed(n) for n in implement
        )
        if not implement and previous_facts:
            # Per-clause carry: this version does not re-declare the
            # clause, so it carries no evidence against it — neither
            # a wholly verify-only version (clearance-v2) nor an
            # implement-bearing version that simply omits the clause
            # (run 64) may reset landed evidence. A re-declaring
            # version never reaches here for that clause: its own
            # stamp stands, FAIL included.
            previous = previous_facts.get(clause_id) or {}
            previous_nodes = list(previous.get("implement_nodes") or [])
            if previous_nodes:
                implement = previous_nodes
                implement_passed = bool(previous.get("implement_passed"))
        facts[clause_id] = {
            "implement_nodes": implement,
            "verify_nodes": verify,
            "failed_verify_nodes": [n for n in verify if _failed(n)],
            "implement_passed": implement_passed,
            "probe_failed": clause_id in probe_failed,
        }
    return facts


def landed_clause_ids(facts: Any) -> set[str]:
    """Clause ids whose implementation already landed and PASSed.

    The delta-legality seam (mislabel-sample diagnosis 2026-12-21,
    runs 58/59/60 at bb8925c): the evidence standard for "already
    landed" is a clause_system_facts entry with implement_passed
    true AND a non-empty implement_nodes list -- the system-stamped
    record that named implementation nodes ran and passed in an
    earlier version of this run. implement_passed alone, with no
    nodes behind it, is not evidence and does not land a clause.
    Anything else (no facts, a malformed entry, a failed or absent
    implementation) leaves the clause unlanded, and the #155/#163
    guards judge it exactly as before.
    """
    landed: set[str] = set()
    if not isinstance(facts, dict):
        return landed
    for clause_id, fact in facts.items():
        if not isinstance(fact, dict):
            continue
        if fact.get("implement_passed") and list(
            fact.get("implement_nodes") or []
        ):
            landed.add(str(clause_id))
    return landed
