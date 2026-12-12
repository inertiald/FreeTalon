"""Per-gate adapters: run ONE fixture against ONE gate's seam.

Every adapter is deterministic and offline (design 1.2): no LLM call,
no network, no Ollama, no wall-clock dependence. Each returns
``(actual_verdict, diagnostic, produced_code)`` where the verdict is
in the schema vocabulary. Fixtures materialize their synthetic repo
tree (``context.repo_files``) into a fresh temp dir per run -- never
the live FreeTalon tree (design 1.2).
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from .registry import GATES_BY_ID
from .schema import Fixture


@dataclass
class AdapterResult:
    actual_verdict: str
    diagnostic: str = ""
    produced_code: str | None = None


class _Ctx:
    """Per-run fixture context: a temp repo tree + declared context."""

    def __init__(self, fixture: Fixture):
        self.fixture = fixture
        self.payload: dict[str, Any] = dict(fixture.input.get("payload") or {})
        self.context: dict[str, Any] = dict(fixture.input.get("context") or {})
        self._tmp = tempfile.TemporaryDirectory(prefix="gate-cal-")
        self.root = Path(self._tmp.name)
        for rel, content in (self.context.get("repo_files") or {}).items():
            target = self.root / str(rel)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(str(content), encoding="utf-8")

    def cleanup(self) -> None:
        self._tmp.cleanup()

    @property
    def clauses(self):
        return self.context.get("clauses")

    @property
    def goal_text(self):
        return self.context.get("goal_text")


def _plan_nodes(payload: dict[str, Any]):
    from freetalon.orchestrator.models import PlanNode

    return [PlanNode.model_validate(n) for n in payload.get("nodes") or []]


# --- plan validator adapters -------------------------------------------


def _raised_code(exc: Exception) -> str | None:
    """PlanError codes ride on the raise as ``plan_errors``."""
    errors = getattr(exc, "plan_errors", None) or []
    for error in errors:
        code = getattr(error, "code", None)
        if code:
            return str(code)
    return None


def _adapt_raw_nodes_schema(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import planner

    try:
        planner._validate_raw_nodes(
            ctx.payload.get("raw_nodes") or [], repo_root=ctx.root)
    except Exception as exc:  # schema errors are collected into one raise
        return AdapterResult(
            "reject", str(exc), _raised_code(exc) or "node_schema")
    return AdapterResult("accept")


def _adapt_normalize(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import planner

    try:
        planner.normalize_plan_nodes(
            ctx.payload.get("raw_nodes") or [], repo_root=ctx.root)
    except Exception as exc:
        return AdapterResult("reject", str(exc), _raised_code(exc))
    return AdapterResult("accept")


def _adapt_duplicate_keys(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import planner

    errors, _dups = planner._duplicate_key_errors(
        str(ctx.payload.get("raw_text", "")))
    if errors:
        return AdapterResult("reject", "; ".join(errors), "duplicate_keys")
    return AdapterResult("accept")


def _adapt_collect(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import planner

    gate = GATES_BY_ID[ctx.fixture.gate_id]
    nodes = _plan_nodes(ctx.payload)
    kwargs: dict[str, Any] = {}
    if "clauses" in ctx.context:
        kwargs["clauses"] = ctx.context["clauses"]
    if "clause_mode" in ctx.context:
        kwargs["clause_mode"] = ctx.context["clause_mode"]
    if "clause_required" in ctx.context:
        kwargs["clause_required"] = ctx.context["clause_required"]
    if "skeleton" in ctx.context:
        kwargs["skeleton"] = bool(ctx.context["skeleton"])
    if ctx.context.get("build_index"):
        # Index-dependent gates (PV-10/11/12/25) only register when
        # the collector is given a repo index; the index walks the
        # fixture tree's freetalon/ package (repo_index contract).
        from freetalon.orchestrator.repo_index import build_repo_index

        kwargs["index"] = build_repo_index(ctx.root)
    if ctx.goal_text is not None:
        kwargs["goal_text"] = ctx.goal_text
    records, _cheap = planner._collect_plan_error_records(
        nodes, repo_root=ctx.root, **kwargs)
    for record in records:
        if record.code in gate.codes:
            return AdapterResult("reject", record.message, record.code)
    return AdapterResult(
        "accept", "; ".join(f"{r.code}: {r.message}" for r in records))


def _adapt_clause_coverage(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import contract_clauses

    nodes = _plan_nodes(ctx.payload)
    errors = contract_clauses.clause_coverage_errors(
        nodes, list(ctx.clauses or []))
    if errors:
        return AdapterResult("reject", "; ".join(errors), "clause_coverage")
    return AdapterResult("accept")


def _adapt_filled_candidate(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import planner

    errors = planner._filled_candidate_errors(
        dict(ctx.payload.get("candidate") or {}),
        list(ctx.payload.get("prior_dicts") or []),
        ctx.root,
        ctx.goal_text,
        clauses=ctx.clauses,
    )
    if errors:
        return AdapterResult("reject", "; ".join(errors), "filled_candidate")
    return AdapterResult("accept")


def _adapt_fill_surface(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import planner

    errors = planner._fill_import_grounding_errors(
        str(ctx.payload.get("content", "")),
        str(ctx.payload.get("target", "")),
        list(ctx.payload.get("dicts") or []),
        list(ctx.payload.get("prior_dicts") or []),
        ctx.root,
        list(ctx.payload.get("plan_written") or []),
    )
    if errors:
        return AdapterResult("reject", "; ".join(errors), "import_grounding")
    return AdapterResult("accept")


def _adapt_grounding_module(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import grounding

    mode = str(ctx.payload.get("mode", "edit"))
    old = str(ctx.payload.get("old_source", ""))
    new = str(ctx.payload.get("new_source", ""))
    if mode == "attribute":
        violations = grounding.attribute_grounding_violations(old, new)
    elif mode == "import":
        modules = dict(ctx.payload.get("modules") or {})
        violations = grounding.import_grounding_violations(
            new,
            importer_package=tuple(ctx.payload.get("importer_package") or ()),
            importer_module=ctx.payload.get("importer_module"),
            resolve_module=lambda name: modules.get(name),
            module_planned=lambda name: bool(
                (ctx.payload.get("planned") or {}).get(name, False)),
        )
    else:
        violations = grounding.edit_grounding_violations(old, new)
    if violations:
        return AdapterResult("reject", "; ".join(violations), "grounding")
    return AdapterResult("accept")


# --- execution judge adapters -------------------------------------------


def _criterion_verdict(result: dict[str, Any]) -> str:
    if not result.get("measured"):
        return "unmeasurable"
    return "pass" if result.get("passed") else "fail"


def _adapt_criterion(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import measure

    result = measure.evaluate_criterion(
        dict(ctx.payload.get("criterion") or {}),
        dict(ctx.payload.get("envelope") or {}),
        ctx.root,
    )
    return AdapterResult(
        _criterion_verdict(result), str(result.get("detail", "")))


def _adapt_measure_node(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import measure
    from freetalon.orchestrator.models import PlanNode

    node = PlanNode.model_validate(ctx.payload.get("node") or {})
    record = measure.measure_node(
        node, dict(ctx.payload.get("envelope") or {}), ctx.root)
    verdict = str(record.get("verdict", ""))
    mapping = {"PASS": "pass", "FAIL": "fail", "UNMEASURABLE": "unmeasurable"}
    return AdapterResult(
        mapping.get(verdict, verdict.lower()),
        str(record.get("detail", "")))


def _adapt_contract_probes(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import contract_clauses

    records = contract_clauses.run_contract_probes(
        list(ctx.clauses or []), ctx.root)
    failed = [r for r in records if not r.get("ok")]
    if not records:
        return AdapterResult("unmeasurable", "no probe records produced")
    if failed:
        return AdapterResult(
            "fail", "; ".join(str(r.get("detail", "")) for r in failed))
    return AdapterResult("pass", "all probes ok")


def _adapt_clause_states(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import contract_clauses

    nodes = _plan_nodes(ctx.payload)
    states = contract_clauses.clause_states(
        list(ctx.clauses or []), nodes,
        list(ctx.payload.get("probe_results") or []),
        waivers=ctx.payload.get("waivers"),
    )
    clause_id = str(ctx.payload.get("clause_id", ""))
    state = (states.get(clause_id) or {}).get("state", "")
    return AdapterResult(str(state), f"clause {clause_id} state={state}")


def _adapt_judge_decide(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator.judge import Judge
    from freetalon.orchestrator.models import ExecutionPlan, RunBudget

    plan = ExecutionPlan.model_validate(ctx.payload.get("plan") or {})
    judge = Judge(RunBudget())
    for node_id, streak in (ctx.payload.get("unmeasurable_streak") or {}).items():
        judge.unmeasurable_streak[str(node_id)] = int(streak)
    decision = judge.decide(plan, list(ctx.payload.get("measurements") or []))
    return AdapterResult(
        str(decision.decision.value), str(decision.reason))


def _adapt_check_states(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import judge as judge_module

    mode = str(ctx.payload.get("mode", "states"))
    if mode == "regressed":
        history = {
            str(key): {int(version): bool(ok) for version, ok in states.items()}
            for key, states in (ctx.payload.get("history") or {}).items()
        }
        facts = judge_module.regressed_checks(
            history,
            dict(ctx.payload.get("labels") or {}),
            dict(ctx.payload.get("details") or {}),
            int(ctx.payload.get("current_version", 0)),
        )
        if facts:
            return AdapterResult(
                "fail", "; ".join(str(f.get("label", f)) for f in facts))
        return AdapterResult("pass", "no regressed checks")
    states = judge_module.check_states(
        list(ctx.payload.get("measurements") or []),
        list(ctx.payload.get("probe_results") or []),
    )
    key = str(ctx.payload.get("key", ""))
    entry = states.get(key)
    if entry is None:
        return AdapterResult("unmeasurable", f"no state for key {key!r}")
    return AdapterResult(
        "pass" if entry.get("ok") else "fail", str(entry.get("detail", "")))


def _adapt_delta_repeat(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator.judge import Judge
    from freetalon.orchestrator.models import RunBudget

    judge = Judge(RunBudget())
    error = judge.validate_delta_plan(
        dict(ctx.payload.get("brief") or {}),
        _plan_nodes(ctx.payload),
        known_failures={
            tuple(k) for k in (ctx.payload.get("known_failures") or [])
        } or None,
        known_failure_records=list(
            ctx.payload.get("known_failure_records") or []) or None,
        repo_root=ctx.root,
    )
    if error:
        return AdapterResult("veto", str(error))
    return AdapterResult("proceed")


def _adapt_approach_repeat(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import judge as judge_module
    from freetalon.orchestrator import memory as memory_module
    from freetalon.orchestrator.models import PlanNode

    nodes = _plan_nodes(ctx.payload)
    records = list(ctx.payload.get("records") or [])
    # Fixtures may declare records by example node instead of by raw
    # signature: the signature is a hash of the approach, computed
    # here by the same code the gate uses (never hand-written).
    for spec in ctx.payload.get("record_specs") or []:
        record_node = PlanNode.model_validate(spec.get("node") or {})
        approach = memory_module.approach_for(record_node)
        records.append({
            "signature": memory_module.signature_from_approach(approach),
            "approach": approach,
            "verdict": spec.get("verdict", "FAIL"),
            "run_id": spec.get("run_id", "run-hist"),
            "node_id": record_node.id,
            "ts": spec.get("ts", "2026-11-18T00:00:00+00:00"),
            "lesson": spec.get("lesson", "a lesson"),
        })
    assessment = judge_module.assess_approach_repeat(nodes[0], records)
    if assessment is None:
        return AdapterResult("proceed", "not a repeat")
    veto = bool(getattr(assessment, "veto", False)) or (
        "veto" in str(getattr(assessment, "verdict", "")).lower())
    detail = str(getattr(assessment, "detail", "") or assessment)
    return AdapterResult("veto" if veto else "proceed", detail)


def _adapt_stagnation(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator.judge import Judge
    from freetalon.orchestrator.models import RunBudget

    judge = Judge(RunBudget())
    error = judge._stagnation_gate_error(
        dict(ctx.payload.get("brief") or {}), _plan_nodes(ctx.payload))
    if error:
        return AdapterResult("veto", str(error))
    return AdapterResult("proceed")


def _adapt_hollow_evidence(ctx: _Ctx) -> AdapterResult:
    from freetalon.orchestrator import critic

    mode = str(ctx.payload.get("mode", "confession"))
    if mode == "quote":
        lines = [str(x) for x in ctx.payload.get("content_lines") or []]
        ok = critic._quote_verified(str(ctx.payload.get("quote", "")), lines)
        return AdapterResult(
            "pass" if ok else "fail",
            "quote verified" if ok else "quote not present verbatim")
    hit = critic.deterministic_hollow_evidence(
        str(ctx.payload.get("shown_content", "")))
    if hit is not None:
        line, marker = hit
        return AdapterResult("reject", f"{marker}: {line}", "hollow_evidence")
    return AdapterResult("accept", "no confession-bound literal")


ADAPTERS: dict[str, Callable[[_Ctx], AdapterResult]] = {
    "raw_nodes_schema": _adapt_raw_nodes_schema,
    "normalize": _adapt_normalize,
    "duplicate_keys": _adapt_duplicate_keys,
    "collect": _adapt_collect,
    "clause_coverage": _adapt_clause_coverage,
    "filled_candidate": _adapt_filled_candidate,
    "fill_surface": _adapt_fill_surface,
    "grounding_module": _adapt_grounding_module,
    "criterion": _adapt_criterion,
    "measure_node": _adapt_measure_node,
    "contract_probes": _adapt_contract_probes,
    "clause_states": _adapt_clause_states,
    "judge_decide": _adapt_judge_decide,
    "check_states": _adapt_check_states,
    "delta_repeat": _adapt_delta_repeat,
    "approach_repeat": _adapt_approach_repeat,
    "stagnation": _adapt_stagnation,
    "hollow_evidence": _adapt_hollow_evidence,
}


def run_fixture(fixture: Fixture) -> AdapterResult:
    """Run one fixture once against its gate's adapter."""
    gate = GATES_BY_ID[fixture.gate_id]
    adapter = ADAPTERS[gate.adapter]
    ctx = _Ctx(fixture)
    try:
        return adapter(ctx)
    finally:
        ctx.cleanup()
