"""Structured holdout task definitions.

A TaskDefinition is the single source from which BOTH the contract
(the spec the loop sees, copied into its worktree) and the hidden
acceptance tests (rendered grading-side, never in the worktree) are
generated. Because both artifacts render from one definition, a
mutation applied to the definition re-renders a consistent pair:
passing the base but failing the mutated variant means the loop
memorized structure instead of implementing the contract.

Definitions are JSON files in the held-out area
(tools/heldout/holdout_data/rung1/). This module is generic
machinery: it contains no task data and no expected values.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field as dc_field
from pathlib import Path
from typing import Any, Optional

FIELD_TYPES = ("str", "int", "float", "bool", "str_list", "int_list", "enum")
COMPUTED_KINDS = ("product", "div_floor", "band", "overdue", "sum_list")
ACTION_KINDS = ("increment", "adjust", "transition", "vote")
FILTER_MATCHES = ("eq", "substring", "contains_field", "gte", "lte")
ENGINES = ("json", "sqlite")


@dataclass
class Field:
    name: str
    type: str
    required: bool = False
    default: Any = None
    has_default: bool = False
    nonempty: bool = False
    max_len: Optional[int] = None
    min_value: Optional[float] = None
    max_value: Optional[float] = None
    unique: bool = False
    choices: tuple = ()
    format: Optional[str] = None  # "email" | "url" | None
    max_items: Optional[int] = None
    item_max_len: Optional[int] = None
    readonly: bool = False
    derived: Optional[str] = None  # e.g. "zeros_like:options"

    @classmethod
    def from_dict(cls, d: dict) -> "Field":
        return cls(
            name=d["name"],
            type=d["type"],
            required=bool(d.get("required", False)),
            default=d.get("default"),
            has_default="default" in d,
            nonempty=bool(d.get("nonempty", False)),
            max_len=d.get("max_len"),
            min_value=d.get("min"),
            max_value=d.get("max"),
            unique=bool(d.get("unique", False)),
            choices=tuple(d.get("choices", ())),
            format=d.get("format"),
            max_items=d.get("max_items"),
            item_max_len=d.get("item_max_len"),
            readonly=bool(d.get("readonly", False)),
            derived=d.get("derived"),
        )

    def to_dict(self) -> dict:
        out: dict[str, Any] = {"name": self.name, "type": self.type}
        if self.required:
            out["required"] = True
        if self.has_default:
            out["default"] = self.default
        if self.nonempty:
            out["nonempty"] = True
        if self.max_len is not None:
            out["max_len"] = self.max_len
        if self.min_value is not None:
            out["min"] = self.min_value
        if self.max_value is not None:
            out["max"] = self.max_value
        if self.unique:
            out["unique"] = True
        if self.choices:
            out["choices"] = list(self.choices)
        if self.format:
            out["format"] = self.format
        if self.max_items is not None:
            out["max_items"] = self.max_items
        if self.item_max_len is not None:
            out["item_max_len"] = self.item_max_len
        if self.readonly:
            out["readonly"] = True
        if self.derived:
            out["derived"] = self.derived
        return out


@dataclass
class Computed:
    name: str
    kind: str
    a: Optional[str] = None
    b: Optional[str] = None
    field: Optional[str] = None
    divisor: Optional[int] = None
    bands: tuple = ()  # ((max_inclusive, label), ...)
    else_label: Optional[str] = None
    due_field: Optional[str] = None
    done_field: Optional[str] = None

    @classmethod
    def from_dict(cls, d: dict) -> "Computed":
        return cls(
            name=d["name"],
            kind=d["kind"],
            a=d.get("a"),
            b=d.get("b"),
            field=d.get("field"),
            divisor=d.get("divisor"),
            bands=tuple((row[0], row[1]) for row in d.get("bands", ())),
            else_label=d.get("else_label"),
            due_field=d.get("due_field"),
            done_field=d.get("done_field"),
        )

    def to_dict(self) -> dict:
        out: dict[str, Any] = {"name": self.name, "kind": self.kind}
        for key in ("a", "b", "field", "divisor", "else_label",
                    "due_field", "done_field"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        if self.bands:
            out["bands"] = [list(row) for row in self.bands]
        return out


@dataclass
class Action:
    name: str  # route suffix + store method name
    kind: str
    field: Optional[str] = None
    param: Optional[str] = None
    set_ts: Optional[str] = None
    from_value: Any = None
    to_value: Any = None
    min_value: Optional[float] = None
    counts_field: Optional[str] = None

    @classmethod
    def from_dict(cls, d: dict) -> "Action":
        return cls(
            name=d["name"],
            kind=d["kind"],
            field=d.get("field"),
            param=d.get("param"),
            set_ts=d.get("set_ts"),
            from_value=d.get("from"),
            to_value=d.get("to"),
            min_value=d.get("min_value"),
            counts_field=d.get("counts_field"),
        )

    def to_dict(self) -> dict:
        out: dict[str, Any] = {"name": self.name, "kind": self.kind}
        for key in ("field", "param", "set_ts", "min_value", "counts_field"):
            value = getattr(self, key)
            if value is not None:
                out[key] = value
        if self.from_value is not None:
            out["from"] = self.from_value
        if self.to_value is not None:
            out["to"] = self.to_value
        return out


@dataclass
class Filter:
    param: str
    field: str
    match: str

    @classmethod
    def from_dict(cls, d: dict) -> "Filter":
        return cls(param=d["param"], field=d["field"], match=d["match"])

    def to_dict(self) -> dict:
        return {"param": self.param, "field": self.field, "match": self.match}


@dataclass
class ListSpec:
    filters: tuple = ()
    sort_field: Optional[str] = None
    sort_order: str = "asc"

    @classmethod
    def from_dict(cls, d: dict) -> "ListSpec":
        sort = d.get("sort") or {}
        return cls(
            filters=tuple(Filter.from_dict(f) for f in d.get("filters", ())),
            sort_field=sort.get("field"),
            sort_order=sort.get("order", "asc"),
        )

    def to_dict(self) -> dict:
        out: dict[str, Any] = {"filters": [f.to_dict() for f in self.filters]}
        if self.sort_field:
            out["sort"] = {"field": self.sort_field, "order": self.sort_order}
        return out


@dataclass
class Aggregate:
    route_suffix: str = "stats"
    sum_field: Optional[str] = None
    group_by: Optional[str] = None

    @classmethod
    def from_dict(cls, d: dict) -> "Aggregate":
        return cls(
            route_suffix=d.get("route_suffix", "stats"),
            sum_field=d.get("sum_field"),
            group_by=d.get("group_by"),
        )

    def to_dict(self) -> dict:
        out: dict[str, Any] = {"route_suffix": self.route_suffix}
        if self.sum_field:
            out["sum_field"] = self.sum_field
        if self.group_by:
            out["group_by"] = self.group_by
        return out


@dataclass
class LatencyClause:
    max_ms: int = 1000
    seed_records: int = 500
    requests: int = 10

    @classmethod
    def from_dict(cls, d: dict) -> "LatencyClause":
        return cls(
            max_ms=int(d.get("max_ms", 1000)),
            seed_records=int(d.get("seed_records", 500)),
            requests=int(d.get("requests", 10)),
        )

    def to_dict(self) -> dict:
        return {
            "max_ms": self.max_ms,
            "seed_records": self.seed_records,
            "requests": self.requests,
        }


@dataclass
class TaskDefinition:
    task_id: str
    rung: int
    title: str
    package: str
    store_class: str
    error_base: str
    invalid_error: str
    notfound_error: str
    duplicate_error: str
    transition_error: str
    resource_singular: str
    resource_plural: str
    base_route: str
    alt_base_route: Optional[str]
    id_prefix: str
    fields: tuple
    renamable_field: Optional[str]
    alt_field_name: Optional[str]
    computed: tuple = ()
    actions: tuple = ()
    list_spec: ListSpec = dc_field(default_factory=ListSpec)
    aggregate: Optional[Aggregate] = None
    engine: str = "json"
    latency: Optional[LatencyClause] = None
    env_prefix: str = ""
    port: int = 8090
    intro: str = ""
    test_seed: dict = dc_field(default_factory=dict)

    # -- derived helpers -------------------------------------------------
    def field(self, name: str) -> Field:
        for f in self.fields:
            if f.name == name:
                return f
        raise KeyError(name)

    def writable_fields(self) -> list:
        return [f for f in self.fields if not f.readonly]

    def unique_fields(self) -> list:
        return [f for f in self.fields if f.unique]

    def store_path_default(self) -> str:
        ext = "db" if self.engine == "sqlite" else "json"
        return f"/home/seeker/freetalon-workspace/{self.package}-store.{ext}"

    # -- (de)serialization ------------------------------------------------
    @classmethod
    def from_dict(cls, d: dict) -> "TaskDefinition":
        return cls(
            task_id=d["task_id"],
            rung=int(d["rung"]),
            title=d["title"],
            package=d["package"],
            store_class=d["store_class"],
            error_base=d["error_base"],
            invalid_error=d["invalid_error"],
            notfound_error=d["notfound_error"],
            duplicate_error=d["duplicate_error"],
            transition_error=d.get("transition_error", "InvalidTransition"),
            resource_singular=d["resource_singular"],
            resource_plural=d["resource_plural"],
            base_route=d["base_route"],
            alt_base_route=d.get("alt_base_route"),
            id_prefix=d["id_prefix"],
            fields=tuple(Field.from_dict(f) for f in d["fields"]),
            renamable_field=d.get("renamable_field"),
            alt_field_name=d.get("alt_field_name"),
            computed=tuple(Computed.from_dict(c) for c in d.get("computed", ())),
            actions=tuple(Action.from_dict(a) for a in d.get("actions", ())),
            list_spec=ListSpec.from_dict(d.get("list", {})),
            aggregate=(Aggregate.from_dict(d["aggregate"])
                       if d.get("aggregate") else None),
            engine=d.get("engine", "json"),
            latency=(LatencyClause.from_dict(d["latency"])
                     if d.get("latency") else None),
            env_prefix=d.get("env_prefix", d["package"].upper()),
            port=int(d.get("port", 8090)),
            intro=d.get("intro", ""),
            test_seed=d.get("test_seed", {}),
        )

    def to_dict(self) -> dict:
        out: dict[str, Any] = {
            "task_id": self.task_id,
            "rung": self.rung,
            "title": self.title,
            "package": self.package,
            "store_class": self.store_class,
            "error_base": self.error_base,
            "invalid_error": self.invalid_error,
            "notfound_error": self.notfound_error,
            "duplicate_error": self.duplicate_error,
            "transition_error": self.transition_error,
            "resource_singular": self.resource_singular,
            "resource_plural": self.resource_plural,
            "base_route": self.base_route,
            "id_prefix": self.id_prefix,
            "fields": [f.to_dict() for f in self.fields],
            "computed": [c.to_dict() for c in self.computed],
            "actions": [a.to_dict() for a in self.actions],
            "list": self.list_spec.to_dict(),
            "engine": self.engine,
            "env_prefix": self.env_prefix,
            "port": self.port,
        }
        if self.alt_base_route:
            out["alt_base_route"] = self.alt_base_route
        if self.renamable_field:
            out["renamable_field"] = self.renamable_field
        if self.alt_field_name:
            out["alt_field_name"] = self.alt_field_name
        if self.aggregate:
            out["aggregate"] = self.aggregate.to_dict()
        if self.latency:
            out["latency"] = self.latency.to_dict()
        if self.intro:
            out["intro"] = self.intro
        if self.test_seed:
            out["test_seed"] = self.test_seed
        return out

    def validate(self) -> list:
        """Structural problems with the definition (empty = valid)."""
        problems: list[str] = []
        names = [f.name for f in self.fields]
        if len(names) != len(set(names)):
            problems.append("duplicate field names")
        for f in self.fields:
            if f.type not in FIELD_TYPES:
                problems.append(f"field {f.name}: unknown type {f.type}")
            if f.type == "enum" and not f.choices:
                problems.append(f"field {f.name}: enum without choices")
        for c in self.computed:
            if c.kind not in COMPUTED_KINDS:
                problems.append(f"computed {c.name}: unknown kind {c.kind}")
        for a in self.actions:
            if a.kind not in ACTION_KINDS:
                problems.append(f"action {a.name}: unknown kind {a.kind}")
        for flt in self.list_spec.filters:
            if flt.match not in FILTER_MATCHES:
                problems.append(f"filter {flt.param}: unknown match {flt.match}")
            if flt.field not in names:
                problems.append(f"filter {flt.param}: unknown field {flt.field}")
        if self.engine not in ENGINES:
            problems.append(f"unknown engine {self.engine}")
        if self.renamable_field and self.renamable_field not in names:
            problems.append("renamable_field not a field")
        if bool(self.renamable_field) != bool(self.alt_field_name):
            problems.append("renamable_field and alt_field_name come in pairs")
        return problems


def load_definition(path) -> TaskDefinition:
    data = json.loads(Path(path).read_text())
    defn = TaskDefinition.from_dict(data)
    problems = defn.validate()
    if problems:
        raise ValueError(f"{path}: " + "; ".join(problems))
    return defn
