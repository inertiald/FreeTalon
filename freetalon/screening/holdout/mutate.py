"""Procedural mutation operators for holdout task definitions.

Each operator transforms a TaskDefinition; the contract and the
hidden tests are then re-rendered from the mutated definition, so
the pair stays consistent. A loop that passes the base task but
fails its mutated variant memorized the base task's structure
instead of implementing the contract in front of it.
"""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any

from .model import LatencyClause, TaskDefinition

OPERATORS = ("rename_endpoints", "swap_database", "alter_schema",
             "inject_latency")


@dataclass
class Mutation:
    operator: str
    detail: dict

    def to_dict(self) -> dict:
        return {"operator": self.operator, "detail": self.detail}


def _rename_field(defn: TaskDefinition, old: str, new: str) -> None:
    for f in defn.fields:
        if f.name == old:
            f.name = new
        if f.derived and f.derived.endswith(":" + old):
            f.derived = f.derived.split(":", 1)[0] + ":" + new
    for c in defn.computed:
        for attr in ("a", "b", "field", "due_field", "done_field"):
            if getattr(c, attr) == old:
                setattr(c, attr, new)
    for a in defn.actions:
        for attr in ("field", "counts_field"):
            if getattr(a, attr) == old:
                setattr(a, attr, new)
    for flt in defn.list_spec.filters:
        if flt.field == old:
            flt.field = new
    if defn.list_spec.sort_field == old:
        defn.list_spec.sort_field = new
    if defn.aggregate:
        if defn.aggregate.sum_field == old:
            defn.aggregate.sum_field = new
        if defn.aggregate.group_by == old:
            defn.aggregate.group_by = new
    if defn.renamable_field == old:
        defn.renamable_field = new


def mutate_definition(defn: TaskDefinition, operator: str):
    """Return (mutated_definition, Mutation). The input is not modified."""
    mutated = copy.deepcopy(defn)
    if operator == "rename_endpoints":
        if not defn.alt_base_route:
            raise ValueError(f"{defn.task_id}: no alt_base_route defined")
        old = mutated.base_route
        mutated.base_route = defn.alt_base_route
        detail = {"from_route": old, "to_route": defn.alt_base_route}
    elif operator == "swap_database":
        if defn.engine != "json":
            raise ValueError(f"{defn.task_id}: swap_database expects the json engine")
        mutated.engine = "sqlite"
        detail = {"from_engine": "json", "to_engine": "sqlite"}
    elif operator == "alter_schema":
        if not defn.renamable_field or not defn.alt_field_name:
            raise ValueError(f"{defn.task_id}: no renamable field defined")
        _rename_field(mutated, defn.renamable_field, defn.alt_field_name)
        detail = {"field": defn.renamable_field, "to": defn.alt_field_name}
    elif operator == "inject_latency":
        if defn.latency is not None:
            raise ValueError(f"{defn.task_id}: latency clause already present")
        mutated.latency = LatencyClause()
        detail = {"max_ms": mutated.latency.max_ms,
                  "seed_records": mutated.latency.seed_records,
                  "requests": mutated.latency.requests}
    else:
        raise ValueError(f"unknown mutation operator {operator}")
    problems = mutated.validate()
    if problems:
        raise ValueError(f"mutation produced an invalid definition: {problems}")
    return mutated, Mutation(operator=operator, detail=detail)


def apply_mutation(defn: TaskDefinition, operator: str):
    """Convenience: (mutated_definition, mutation_dict)."""
    mutated, mutation = mutate_definition(defn, operator)
    return mutated, mutation.to_dict()
