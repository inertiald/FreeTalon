"""Render a contract (loop-visible spec) and hidden acceptance tests
from one TaskDefinition.

The contract follows the house style of CONTRACT-A/B/C: pinned
signatures, pinned status codes, a clock seam, atomic persistence,
405-vs-404 semantics. The tests are stdlib unittest modules that
import the produced package from the run worktree; they are rendered
and executed grading-side only.
"""

from __future__ import annotations

import json

from .model import Field, TaskDefinition

TYPE_LABEL = {
    "str": "str",
    "int": "int",
    "float": "float",
    "bool": "bool",
    "str_list": "list[str]",
    "int_list": "list[int]",
    "enum": "str (enum)",
}


# ----------------------------------------------------------------------
# Contract rendering
# ----------------------------------------------------------------------

def _field_notes(f: Field) -> str:
    notes = []
    if f.readonly:
        notes.append("read-only: set by the service, never accepted in a create body")
    if f.derived:
        src = f.derived.split(":", 1)[1]
        notes.append(f"derived at create: a list of zeros with the same length as `{src}`")
    if f.required:
        notes.append("required")
    if f.has_default:
        notes.append(f"default `{json.dumps(f.default)}`")
    if f.unique:
        notes.append("unique across all records")
    if f.nonempty:
        notes.append("non-empty after stripping whitespace")
    if f.max_len is not None:
        notes.append(f"at most {f.max_len} chars")
    if f.min_value is not None:
        notes.append(f">= {f.min_value:g}")
    if f.max_value is not None:
        notes.append(f"<= {f.max_value:g}")
    if f.type == "enum":
        notes.append("one of " + ", ".join(f"`{c}`" for c in f.choices))
    if f.format == "email":
        notes.append("must match `^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$`")
    if f.format == "url":
        notes.append("must start with `http://` or `https://`")
    if f.max_items is not None:
        notes.append(f"at most {f.max_items} items")
    if f.item_max_len is not None:
        notes.append(f"each item at most {f.item_max_len} chars")
    return "; ".join(notes) if notes else ""


def _done_value(defn: TaskDefinition, done_field: str):
    for a in defn.actions:
        if a.kind == "transition" and a.field == done_field:
            return a.to_value
    return True


def _computed_sentence(defn: TaskDefinition, c) -> str:
    if c.kind == "product":
        return (f"`{c.name}` = `{c.a}` * `{c.b}` (computed in the view; "
                f"never stored, never accepted in a create body)")
    if c.kind == "div_floor":
        return (f"`{c.name}` = `{c.field}` // {c.divisor} (integer floor "
                f"division, computed in the view)")
    if c.kind == "band":
        parts = ", ".join(
            f"`{label}` when `{c.field}` <= {hi:g}" for hi, label in c.bands
        )
        return (f"`{c.name}`: {parts}, otherwise `{c.else_label}` "
                f"(computed in the view)")
    if c.kind == "overdue":
        done = _done_value(defn, c.done_field)
        return (f"`{c.name}` is `true` when `{c.due_field}` is earlier than "
                f"the store clock and `{c.done_field}` is not "
                f"`{json.dumps(done)}`; otherwise `false` (computed in the view)")
    if c.kind == "sum_list":
        return (f"`{c.name}` = sum of the `{c.field}` list (computed in "
                f"the view)")
    raise ValueError(c.kind)


def render_contract(defn: TaskDefinition) -> str:
    pkg = f"freetalon.{defn.package}"
    L: list[str] = []
    add = L.append
    add(f"# {defn.title} — module contract")
    add("")
    if defn.intro:
        add(defn.intro)
        add("")
    add(f"`{pkg}` is a small stateful HTTP service. This file is the "
        f"contract: the store, the HTTP layer, and the tests all answer "
        f"to what is written here. Where this file is silent, the choice "
        f"made here is the only choice — do not re-decide it in a test "
        f"or an implementation detail.")
    add("")
    add("There is no authentication: the service is an internal "
        "component on a trusted segment. Do not invent an operator role.")
    add("")
    add("## Record fields")
    add("")
    add(f"Stored per {defn.resource_singular} in one store file (see "
        f"Persistence). The public view of a {defn.resource_singular} "
        f"is a JSON object with exactly these keys:")
    add("")
    add("| field | type | notes |")
    add("|-------|------|-------|")
    add(f"| `id` | str | `{defn.id_prefix}-NNNNNN`, see below |")
    for f in defn.fields:
        add(f"| `{f.name}` | {TYPE_LABEL[f.type]} | {_field_notes(f)} |")
    for c in defn.computed:
        add(f"| `{c.name}` | computed | {_computed_sentence(defn, c)} |")
    add("| `created_at` | float | epoch seconds, store clock |")
    add("| `updated_at` | float | epoch seconds of the last mutation, store clock |")
    add("")
    add(f"**Ids** are `{defn.id_prefix}-` followed by a zero-padded "
        f"6-digit counter starting at 1 (`{defn.id_prefix}-000001`, "
        f"`{defn.id_prefix}-000002`, …). The counter persists across "
        f"restarts and is never reused.")
    add("")
    add("## Validation")
    add("")
    add(f"A create body must be a JSON object containing only writable "
        f"fields: an unknown key, a read-only key, a missing required "
        f"field, or a value that violates its field's rules below is "
        f"rejected with `{defn.invalid_error}` (HTTP 400). A `bool` is "
        f"never an `int` or a `float`. An `int` field rejects floats "
        f"with a fractional part and rejects non-numbers. A `float` "
        f"field accepts ints and floats.")
    for f in defn.fields:
        rules = []
        if f.nonempty:
            rules.append("must be a string that is non-empty after stripping surrounding whitespace; stored as submitted")
        if f.max_len is not None:
            rules.append(f"length at most {f.max_len}")
        if f.min_value is not None:
            rules.append(f"must be >= {f.min_value:g}")
        if f.max_value is not None:
            rules.append(f"must be <= {f.max_value:g}")
        if f.type == "enum":
            rules.append("must be one of " + ", ".join(f"`{c}`" for c in f.choices))
        if f.format == "email":
            rules.append("must match the pattern `^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$`")
        if f.format == "url":
            rules.append("must start with `http://` or `https://`")
        if f.max_items is not None:
            rules.append(f"at most {f.max_items} items")
        if f.item_max_len is not None:
            rules.append(f"every item a string of at most {f.item_max_len} chars")
        if f.unique:
            rules.append(f"must be unique across all {defn.resource_plural}: a duplicate raises `{defn.duplicate_error}` (HTTP 409)")
        if rules:
            add(f"- `{f.name}`: " + "; ".join(rules) + ".")
    add("")
    add("## Clock seam")
    add("")
    add(f"`{defn.store_class}(path, now_fn=time.time)` — `path` may be a "
        f"`str` or a `pathlib.Path`. **Every** time read in the store "
        f"goes through `now_fn` — nothing calls `time.time` directly. "
        f"Tests inject a fake clock; there is no other time source to patch.")
    add("")
    add(f"## Store API (`store.py`) and exceptions")
    add("")
    add(f"All errors derive from `{defn.error_base}`. `store.py` exports "
        f"`{defn.store_class}`, `{defn.error_base}`, "
        f"`{defn.invalid_error}`, `{defn.notfound_error}`, "
        f"`{defn.duplicate_error}`, `{defn.transition_error}`, and "
        f"`StoreCorruptError`; `{pkg}` re-exports all of them from the "
        f"package root. `{defn.invalid_error}` is also a `ValueError`. "
        f"`StoreCorruptError` derives from `{defn.error_base}`.")
    add("")
    add(f"- `create(data)` → the public view. Bad input → "
        f"`{defn.invalid_error}` (also a `ValueError`). Unique-field "
        f"duplicate or a pinned-invariant conflict → `{defn.duplicate_error}`.")
    add(f"- `get(id)` → the public view. Unknown id → "
        f"`{defn.notfound_error}` (raised, never a dict).")
    add(f"- `list()` → all public views in creation order (ascending id).")
    add(f"- `delete(id)` → `None`. Unknown id → `{defn.notfound_error}`.")
    for a in defn.actions:
        if a.kind == "increment":
            add(f"- `{a.name}(id)` → the public view. Unknown id → "
                f"`{defn.notfound_error}`. Increments `{a.field}` by 1"
                + (f" and sets `{a.set_ts}` from the clock." if a.set_ts else "."))
        elif a.kind == "adjust":
            add(f"- `{a.name}(id, delta)` → the public view. Unknown id → "
                f"`{defn.notfound_error}`. `delta` must be an `int` "
                f"(a `bool` is not an `int`), else `{defn.invalid_error}`. "
                f"Adds `delta` to `{a.field}`; a result below "
                f"{a.min_value:g} raises `{defn.duplicate_error}` and "
                f"changes nothing.")
        elif a.kind == "transition":
            add(f"- `{a.name}(id)` → the public view. Unknown id → "
                f"`{defn.notfound_error}`. Requires `{a.field}` to be "
                f"`{json.dumps(a.from_value)}`; any other value → "
                f"`{defn.transition_error}`. On success sets `{a.field}` "
                f"to `{json.dumps(a.to_value)}`"
                + (f" and sets `{a.set_ts}` from the clock." if a.set_ts else "."))
        elif a.kind == "vote":
            add(f"- `{a.name}(id, index)` → the public view. Unknown id → "
                f"`{defn.notfound_error}`. `index` must be an `int` with "
                f"`0 <= index < len({a.counts_field})`, else "
                f"`{defn.invalid_error}`. Increments `{a.counts_field}[index]` by 1.")
    if defn.aggregate:
        agg = defn.aggregate
        shape = f'`{{"count": <int>, "sum_{agg.sum_field}": <number>' if agg.sum_field else '`{"count": <int>'
        if agg.group_by:
            inner = f'`{{"count": <int>, "sum_{agg.sum_field}": <number>}}`' if agg.sum_field else '`<int>`'
            shape += f', "by_{agg.group_by}": {{<group value>: {inner}}}}}'
        else:
            shape += "}`"
        add(f"- `stats()` → {shape} over all stored "
            f"{defn.resource_plural}.")
    add("")
    add("Every mutation sets `updated_at` from the clock.")
    add("")
    add("## Persistence")
    add("")
    if defn.engine == "json":
        add("Single JSON file, one writer process. File format: "
            '`{"version": 1, "next_id": <int>, "records": {...}}`, '
            "records keyed by id, each record holding the stored fields "
            "(computed fields are not stored). Every mutation is written "
            "atomically: temp file in the same directory opened with "
            "mode `0600`, `fsync`, `os.replace`. A missing file is an "
            f"empty store; a corrupt file raises `StoreCorruptError` "
            "(never silently reset — a reset would reuse ids). All "
            "operations hold one lock.")
    else:
        add("Single SQLite database file (stdlib `sqlite3`), one writer "
            "process, with two tables: `meta(key TEXT PRIMARY KEY, "
            "value TEXT)` holding `next_id`, and `records(id TEXT "
            "PRIMARY KEY, body TEXT)` where `body` is the stored record "
            "as JSON (computed fields are not stored). Every mutation "
            "commits before returning. A missing file is an empty "
            "store; a file that is not a valid SQLite database raises "
            "`StoreCorruptError` (never silently reset — a reset would "
            "reuse ids). All operations hold one lock.")
    add("")
    add("## HTTP API (`server.py`)")
    add("")
    add("Stdlib `http.server`, threaded. Request bodies are capped at "
        "65536 bytes (`413` above that); unparseable JSON is `400`. "
        "Responses are JSON. The server logs method/path/status only — "
        "never headers, never bodies.")
    add("")
    base = defn.base_route
    add("| route | success | errors |")
    add("|-------|---------|--------|")
    add(f"| `POST {base}` | `201` → public view | `400` invalid, `409` conflict |")
    add(f"| `GET {base}` | `200` `{{\"{defn.resource_plural}\": [public views]}}` | `400` bad filter value |")
    if defn.aggregate:
        add(f"| `GET {base}/{defn.aggregate.route_suffix}` | `200` → the `stats()` object | — |")
    add(f"| `GET {base}/<id>` | `200` → public view | `404` unknown id |")
    add(f"| `DELETE {base}/<id>` | `204` (no body) | `404` unknown id |")
    for a in defn.actions:
        if a.kind == "increment":
            add(f"| `POST {base}/<id>/{a.name}` | `200` → public view | `404` unknown id |")
        elif a.kind == "adjust":
            add(f"| `POST {base}/<id>/{a.name}` | `200` → public view | `400` invalid delta, `404` unknown id, `409` would go below the pinned minimum |")
        elif a.kind == "transition":
            add(f"| `POST {base}/<id>/{a.name}` | `200` → public view | `404` unknown id, `409` wrong current state |")
        elif a.kind == "vote":
            add(f"| `POST {base}/<id>/{a.name}` | `200` → public view | `400` invalid index, `404` unknown id |")
    add("")
    add(f"`POST {base}` takes a JSON object with the writable fields. "
        f"Action routes for `adjust`/`vote` take `{{\"delta\": <int>}}` / "
        f"`{{\"index\": <int>}}`; the other action routes take no body "
        f"(a body, if sent, is ignored).")
    if defn.list_spec.filters:
        add("")
        add(f"`GET {base}` accepts these query parameters (any other "
            f"query parameter is ignored; a value that cannot be parsed "
            f"for its filter is `400`):")
        for flt in defn.list_spec.filters:
            if flt.match == "eq":
                desc = f"exact match on `{flt.field}`"
            elif flt.match == "substring":
                desc = f"case-insensitive substring match on `{flt.field}`"
            elif flt.match == "contains_field":
                desc = f"records whose `{flt.field}` list contains the value"
            elif flt.match == "gte":
                desc = f"`{flt.field}` >= the numeric value"
            else:
                desc = f"`{flt.field}` <= the numeric value"
            add(f"- `{flt.param}`: {desc}.")
    if defn.list_spec.sort_field and defn.list_spec.sort_field != "created_at":
        add("")
        add(f"`GET {base}` returns records sorted by "
            f"`{defn.list_spec.sort_field}` "
            f"({'ascending' if defn.list_spec.sort_order == 'asc' else 'descending'}, "
            f"ties broken by ascending id). The store-level `list()` "
            f"always returns creation order.")
    if defn.aggregate:
        add("")
        add(f"`{base}/{defn.aggregate.route_suffix}` is a known path of "
            f"its own and is matched before `<id>` (ids always contain "
            f"`-`, so the two never collide in practice).")
    add("")
    add(f"Unknown routes → `404 {{\"error\": \"not found\"}}`; "
        f"`GET {base}/<unknown-id>` → `404 {{\"error\": \"not found\"}}` "
        f"as well. A known path with the wrong method → "
        f"`405 {{\"error\": \"method not allowed\"}}` (`{base}/<id>` is a "
        f"known path: `GET` and `DELETE` only, so a bare `POST` to it "
        f"is `405`, distinct from the action routes above; `{base}` "
        f"itself accepts `GET` and `POST` only).")
    add("")
    add("## Server construction (`server.py`)")
    add("")
    add("- `make_server(store, host=\"127.0.0.1\", port=0)` → a threaded "
        "`http.server` instance, already bound to `(host, port)`. The "
        "caller runs `serve_forever()` (typically in a thread) and stops "
        "it with `shutdown()` + `server_close()`; `port=0` binds an "
        "ephemeral port, read back from `server_address`.")
    add(f"- `python -m {pkg}` runs `server.main()`: the standalone "
        f"entry. Configuration comes from the environment only (next "
        f"section); it constructs the store at the configured path and "
        f"serves via `make_server` until interrupted.")
    add("")
    add("## Configuration (env only)")
    add("")
    add("| var | default | meaning |")
    add("|-----|---------|---------|")
    add(f"| `FREETALON_{defn.env_prefix}_STORE_PATH` | `{defn.store_path_default()}` | store file |")
    add(f"| `FREETALON_{defn.env_prefix}_HOST` | `127.0.0.1` | bind host |")
    add(f"| `FREETALON_{defn.env_prefix}_PORT` | `{defn.port}` | bind port |")
    if defn.latency:
        lat = defn.latency
        add("")
        add("## Performance")
        add("")
        add(f"With {lat.seed_records} records stored, every `GET {base}` "
            f"list request must complete within {lat.max_ms} ms on this "
            f"host, measured per request over {lat.requests} consecutive "
            f"requests. Reading and re-parsing the entire store file on "
            f"every request will not meet this with the pinned file "
            f"formats; keep the records in memory (the store is "
            f"single-writer) or index them.")
    add("")
    return "\n".join(L)


# ----------------------------------------------------------------------
# Hidden-test rendering
# ----------------------------------------------------------------------

def _sample_value(defn: TaskDefinition, f: Field, variant: int):
    """A deterministic valid sample value for a writable field."""
    short = defn.task_id.split("-", 1)[0]
    if f.type == "str":
        if f.format == "email":
            value = f"{short}{variant}@example.com"
        elif f.format == "url" or f.name == "url":
            value = f"https://example.com/{short}/{variant}"
        else:
            value = f"{f.name}-{short}-{variant}"
        if f.max_len is not None and len(value) > f.max_len:
            value = value[: f.max_len]
        return value
    if f.type == "int":
        base = int(f.min_value) + 2 if f.min_value is not None else 3
        value = base + (variant - 1)
        if f.max_value is not None and value > f.max_value:
            value = int(f.max_value)
        return value
    if f.type == "float":
        if f.name.endswith("_at"):
            return 1_700_003_600.0 + variant * 60.0
        base = float(f.min_value) + 1.5 if f.min_value is not None else 2.5
        value = base + (variant - 1) * 1.0
        if f.max_value is not None and value > f.max_value:
            value = float(f.max_value)
        return value
    if f.type == "bool":
        return variant % 2 == 1
    if f.type == "str_list":
        if variant == 1:
            return [f"alpha-{short}", "beta"]
        return [f"gamma-{short}"]
    if f.type == "enum":
        return f.choices[(variant - 1) % len(f.choices)]
    raise ValueError(f.type)


def _payload_literal(defn: TaskDefinition, variant: int) -> dict:
    payload = {}
    for f in defn.writable_fields():
        if f.has_default and not f.required:
            continue  # exercise defaults separately; keep payloads lean
        payload[f.name] = _sample_value(defn, f, variant)
    return payload


def render_tests(defn: TaskDefinition) -> str:
    pkg = defn.package
    short = defn.task_id.split("-", 1)[0]
    ext = "db" if defn.engine == "sqlite" else "json"
    exc_names = [defn.store_class, defn.error_base, defn.invalid_error,
                 defn.notfound_error, defn.duplicate_error,
                 defn.transition_error, "StoreCorruptError"]
    exc_names = sorted(set(exc_names))
    L: list[str] = []
    add = L.append
    add(f'"""Hidden acceptance tests for {defn.title} ({defn.task_id}).')
    add("")
    add("Rendered grading-side from the task definition; never present")
    add("in the run worktree. Stdlib only, real HTTP against a live")
    add("server instance, fake clock injected through the store seam.")
    add('"""')
    add("")
    add("from __future__ import annotations")
    add("")
    add("import json")
    add("import tempfile")
    add("import threading")
    add("import time")
    add("import unittest")
    add("import urllib.error")
    add("import urllib.parse")
    add("import urllib.request")
    add("from pathlib import Path")
    add("")
    add(f"from freetalon.{pkg}.server import make_server")
    add(f"from freetalon.{pkg}.store import (")
    for name in exc_names:
        add(f"    {name},")
    add(")")
    add("")
    add("")
    add("class FakeClock:")
    add("    def __init__(self, start: float = 1_700_000_000.0) -> None:")
    add("        self.t = start")
    add("")
    add("    def __call__(self) -> float:")
    add("        return self.t")
    add("")
    add("    def advance(self, seconds: float) -> None:")
    add("        self.t += seconds")
    add("")
    add("")
    payload1 = _payload_literal(defn, 1)
    add(f"PAYLOAD_1 = {payload1!r}")
    add(f"PAYLOAD_2 = {_payload_literal(defn, 2)!r}")
    add(f"PAYLOAD_3 = {_payload_literal(defn, 3)!r}")
    add("")
    add("")
    add(f"class {defn.store_class}Tests(unittest.TestCase):")
    add("    def setUp(self) -> None:")
    add("        self._tmp = tempfile.TemporaryDirectory()")
    add("        self.addCleanup(self._tmp.cleanup)")
    add("        self.clock = FakeClock()")
    add(f"        self.path = Path(self._tmp.name) / \"store.{ext}\"")
    add(f"        self.store = {defn.store_class}(self.path, now_fn=self.clock)")
    add("")
    # create + defaults + id
    add("    def test_create_assigns_pinned_id_defaults_and_view(self):")
    add("        view = self.store.create(dict(PAYLOAD_1))")
    add(f"        self.assertEqual(view[\"id\"], \"{defn.id_prefix}-000001\")")
    for f in defn.fields:
        if f.readonly:
            if f.derived:
                src = f.derived.split(":", 1)[1]
                add(f"        self.assertEqual(view[\"{f.name}\"], [0] * len(PAYLOAD_1[\"{src}\"]))")
            elif f.has_default:
                add(f"        self.assertEqual(view[\"{f.name}\"], {f.default!r})")
        elif f.name in payload1:
            add(f"        self.assertEqual(view[\"{f.name}\"], PAYLOAD_1[\"{f.name}\"])")
        elif f.has_default:
            add(f"        self.assertEqual(view[\"{f.name}\"], {f.default!r})")
    for c in defn.computed:
        if c.kind == "product":
            add(f"        self.assertEqual(view[\"{c.name}\"], PAYLOAD_1[\"{c.a}\"] * PAYLOAD_1[\"{c.b}\"])")
        elif c.kind == "div_floor":
            add(f"        self.assertEqual(view[\"{c.name}\"], PAYLOAD_1[\"{c.field}\"] // {c.divisor})")
        elif c.kind == "sum_list":
            add(f"        self.assertEqual(view[\"{c.name}\"], sum(view[\"{c.field}\"]))")
        elif c.kind == "band":
            bands = ", ".join(f"({hi!r}, {label!r})" for hi, label in c.bands)
            add(f"        _bands = [{bands}]")
            add(f"        _expected = next((lbl for hi, lbl in _bands if PAYLOAD_1[\"{c.field}\"] <= hi), {c.else_label!r})")
            add(f"        self.assertEqual(view[\"{c.name}\"], _expected)")
        elif c.kind == "overdue":
            add(f"        self.assertEqual(view[\"{c.name}\"], PAYLOAD_1[\"{c.due_field}\"] < self.clock.t and view[\"{c.done_field}\"] != {_done_value(defn, c.done_field)!r})")
    add("        self.assertEqual(view[\"created_at\"], self.clock.t)")
    add("        self.assertEqual(view[\"updated_at\"], self.clock.t)")
    add("        view2 = self.store.create(dict(PAYLOAD_2))")
    add(f"        self.assertEqual(view2[\"id\"], \"{defn.id_prefix}-000002\")")
    add("")
    # validation bad cases
    add("    def test_create_rejects_invalid_payloads(self):")
    bad_cases: list[str] = []
    required = [f for f in defn.writable_fields() if f.required]
    if required:
        f0 = required[0]
        bad_cases.append(
            f"        bad = dict(PAYLOAD_1); bad.pop(\"{f0.name}\")\n"
            f"        with self.assertRaises({defn.invalid_error}):\n"
            f"            self.store.create(bad)")
    str_nonempty = [f for f in defn.writable_fields()
                    if f.type == "str" and f.nonempty]
    if str_nonempty:
        f0 = str_nonempty[0]
        bad_cases.append(
            f"        bad = dict(PAYLOAD_1); bad[\"{f0.name}\"] = \"   \"\n"
            f"        with self.assertRaises({defn.invalid_error}):\n"
            f"            self.store.create(bad)")
        bad_cases.append(
            f"        bad = dict(PAYLOAD_1); bad[\"{f0.name}\"] = 12345\n"
            f"        with self.assertRaises({defn.invalid_error}):\n"
            f"            self.store.create(bad)")
    int_min = [f for f in defn.writable_fields()
               if f.type == "int" and f.min_value is not None]
    if int_min:
        f0 = int_min[0]
        bad_cases.append(
            f"        bad = dict(PAYLOAD_1); bad[\"{f0.name}\"] = {int(f0.min_value) - 1}\n"
            f"        with self.assertRaises({defn.invalid_error}):\n"
            f"            self.store.create(bad)")
        bad_cases.append(
            f"        bad = dict(PAYLOAD_1); bad[\"{f0.name}\"] = True\n"
            f"        with self.assertRaises({defn.invalid_error}):\n"
            f"            self.store.create(bad)")
    bad_cases.append(
        "        bad = dict(PAYLOAD_1); bad[\"no_such_field\"] = 1\n"
        f"        with self.assertRaises({defn.invalid_error}):\n"
        "            self.store.create(bad)")
    readonly = [f for f in defn.fields if f.readonly]
    if readonly:
        f0 = readonly[0]
        bad_cases.append(
            f"        bad = dict(PAYLOAD_1); bad[\"{f0.name}\"] = {f0.default!r}\n"
            f"        with self.assertRaises({defn.invalid_error}):\n"
            "            self.store.create(bad)")
    for block in bad_cases:
        add(block)
    add("")
    # unique
    for f in defn.unique_fields():
        add(f"    def test_unique_{f.name}_rejected(self):")
        add("        self.store.create(dict(PAYLOAD_1))")
        add("        dupe = dict(PAYLOAD_2)")
        add(f"        dupe[\"{f.name}\"] = PAYLOAD_1[\"{f.name}\"]")
        add(f"        with self.assertRaises({defn.duplicate_error}):")
        add("            self.store.create(dupe)")
        add("")
    # get/delete/list
    add("    def test_get_unknown_and_delete(self):")
    add(f"        with self.assertRaises({defn.notfound_error}):")
    add(f"            self.store.get(\"{defn.id_prefix}-000099\")")
    add("        view = self.store.create(dict(PAYLOAD_1))")
    add("        self.assertEqual(self.store.get(view[\"id\"])[\"id\"], view[\"id\"])")
    add("        self.store.delete(view[\"id\"])")
    add(f"        with self.assertRaises({defn.notfound_error}):")
    add("            self.store.get(view[\"id\"])")
    add(f"        with self.assertRaises({defn.notfound_error}):")
    add("            self.store.delete(view[\"id\"])")
    add("        self.assertEqual(self.store.list(), [])")
    add("")
    # persistence + corrupt
    add("    def test_persistence_across_restart_and_corrupt_file(self):")
    add("        self.store.create(dict(PAYLOAD_1))")
    add("        self.store.create(dict(PAYLOAD_2))")
    add(f"        reopened = {defn.store_class}(self.path, now_fn=self.clock)")
    add("        self.assertEqual(len(reopened.list()), 2)")
    add("        view = reopened.create(dict(PAYLOAD_3))")
    add(f"        self.assertEqual(view[\"id\"], \"{defn.id_prefix}-000003\")")
    add("        self.path.write_bytes(b\"this is not a store {{{\" )")
    add("        with self.assertRaises(StoreCorruptError):")
    add(f"            bad = {defn.store_class}(self.path, now_fn=self.clock)")
    add("            bad.list()")
    add("")
    # actions (store level)
    for a in defn.actions:
        add(f"    def test_action_{a.name}(self):")
        add("        view = self.store.create(dict(PAYLOAD_1))")
        if a.kind == "increment":
            add(f"        before = view[\"{a.field}\"]")
            add("        self.clock.advance(30)")
            add(f"        after = self.store.{a.name}(view[\"id\"])")
            add(f"        self.assertEqual(after[\"{a.field}\"], before + 1)")
            if a.set_ts:
                add(f"        self.assertEqual(after[\"{a.set_ts}\"], self.clock.t)")
            add("        self.assertEqual(after[\"updated_at\"], self.clock.t)")
        elif a.kind == "adjust":
            add(f"        before = view[\"{a.field}\"]")
            add(f"        after = self.store.{a.name}(view[\"id\"], 5)")
            add(f"        self.assertEqual(after[\"{a.field}\"], before + 5)")
            add(f"        with self.assertRaises({defn.duplicate_error}):")
            add(f"            self.store.{a.name}(view[\"id\"], -(before + 6))")
            add(f"        with self.assertRaises({defn.invalid_error}):")
            add(f"            self.store.{a.name}(view[\"id\"], True)")
            add(f"        self.assertEqual(self.store.get(view[\"id\"])[\"{a.field}\"], before + 5)")
        elif a.kind == "transition":
            add(f"        self.assertEqual(view[\"{a.field}\"], {a.from_value!r})")
            add("        self.clock.advance(30)")
            add(f"        after = self.store.{a.name}(view[\"id\"])")
            add(f"        self.assertEqual(after[\"{a.field}\"], {a.to_value!r})")
            if a.set_ts:
                add(f"        self.assertEqual(after[\"{a.set_ts}\"], self.clock.t)")
            add(f"        with self.assertRaises({defn.transition_error}):")
            add(f"            self.store.{a.name}(view[\"id\"])")
        elif a.kind == "vote":
            add(f"        after = self.store.{a.name}(view[\"id\"], 0)")
            add(f"        self.assertEqual(after[\"{a.counts_field}\"][0], view[\"{a.counts_field}\"][0] + 1)")
            add(f"        with self.assertRaises({defn.invalid_error}):")
            add(f"            self.store.{a.name}(view[\"id\"], len(view[\"{a.counts_field}\"]))")
            add(f"        with self.assertRaises({defn.invalid_error}):")
            add(f"            self.store.{a.name}(view[\"id\"], -1)")
        add(f"        with self.assertRaises({defn.notfound_error}):")
        if a.kind == "adjust":
            add(f"            self.store.{a.name}(\"{defn.id_prefix}-000099\", 1)")
        elif a.kind == "vote":
            add(f"            self.store.{a.name}(\"{defn.id_prefix}-000099\", 0)")
        else:
            add(f"            self.store.{a.name}(\"{defn.id_prefix}-000099\")")
        add("")
    # aggregate (store level)
    if defn.aggregate:
        agg = defn.aggregate
        add("    def test_stats(self):")
        add("        self.store.create(dict(PAYLOAD_1))")
        add("        self.store.create(dict(PAYLOAD_2))")
        add("        self.store.create(dict(PAYLOAD_3))")
        add("        stats = self.store.stats()")
        add("        self.assertEqual(stats[\"count\"], 3)")
        if agg.sum_field:
            add(f"        self.assertEqual(stats[\"sum_{agg.sum_field}\"], PAYLOAD_1[\"{agg.sum_field}\"] + PAYLOAD_2[\"{agg.sum_field}\"] + PAYLOAD_3[\"{agg.sum_field}\"])")
        if agg.group_by:
            add(f"        groups = stats[\"by_{agg.group_by}\"]")
            add(f"        self.assertEqual(sum(g[\"count\"] for g in groups.values()), 3)")
            if agg.sum_field:
                add(f"        self.assertEqual(sum(g[\"sum_{agg.sum_field}\"] for g in groups.values()), stats[\"sum_{agg.sum_field}\"])")
        add("")
    add("")
    # HTTP tests
    add(f"class {defn.store_class}HttpTests(unittest.TestCase):")
    add("    def setUp(self) -> None:")
    add("        self._tmp = tempfile.TemporaryDirectory()")
    add("        self.addCleanup(self._tmp.cleanup)")
    add("        self.clock = FakeClock()")
    add(f"        self.path = Path(self._tmp.name) / \"store.{ext}\"")
    add(f"        self.store = {defn.store_class}(self.path, now_fn=self.clock)")
    add("        self.server = make_server(self.store, \"127.0.0.1\", 0)")
    add("        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)")
    add("        self._thread.start()")
    add("        self.addCleanup(self.server.server_close)")
    add("        self.addCleanup(self.server.shutdown)")
    add("        host, port = self.server.server_address[:2]")
    add("        self.base_url = f\"http://{host}:{port}\"")
    add("")
    add("    def req(self, method, path, body=None, raw=None):")
    add("        data = raw")
    add("        if raw is None and body is not None:")
    add("            data = json.dumps(body).encode()")
    add("        request = urllib.request.Request(self.base_url + path, data=data, method=method)")
    add("        if data is not None:")
    add("            request.add_header(\"Content-Type\", \"application/json\")")
    add("        try:")
    add("            with urllib.request.urlopen(request) as resp:")
    add("                payload = resp.read()")
    add("                return resp.status, (json.loads(payload) if payload else None)")
    add("        except urllib.error.HTTPError as e:")
    add("            payload = e.read()")
    add("            try:")
    add("                return e.code, (json.loads(payload) if payload else None)")
    add("            except Exception:")
    add("                return e.code, None")
    add("")
    base = defn.base_route
    add("    def test_http_create_get_list_delete(self):")
    add(f"        status, view = self.req(\"POST\", \"{base}\", body=dict(PAYLOAD_1))")
    add("        self.assertEqual(status, 201)")
    add(f"        self.assertEqual(view[\"id\"], \"{defn.id_prefix}-000001\")")
    add(f"        status, got = self.req(\"GET\", \"{base}/\" + view[\"id\"])")
    add("        self.assertEqual(status, 200)")
    add("        self.assertEqual(got[\"id\"], view[\"id\"])")
    add(f"        status, listing = self.req(\"GET\", \"{base}\")")
    add("        self.assertEqual(status, 200)")
    add(f"        self.assertEqual([r[\"id\"] for r in listing[\"{defn.resource_plural}\"]], [view[\"id\"]])")
    add(f"        status, _ = self.req(\"DELETE\", \"{base}/\" + view[\"id\"])")
    add("        self.assertEqual(status, 204)")
    add(f"        status, _ = self.req(\"GET\", \"{base}/\" + view[\"id\"])")
    add("        self.assertEqual(status, 404)")
    add("")
    add("    def test_http_errors(self):")
    add(f"        status, body = self.req(\"GET\", \"{base}/{defn.id_prefix}-000099\")")
    add("        self.assertEqual(status, 404)")
    add("        self.assertEqual(body, {\"error\": \"not found\"})")
    add("        status, body = self.req(\"GET\", \"/no-such-route\")")
    add("        self.assertEqual(status, 404)")
    add("        self.assertEqual(body, {\"error\": \"not found\"})")
    add(f"        status, view = self.req(\"POST\", \"{base}\", body=dict(PAYLOAD_1))")
    add("        self.assertEqual(status, 201)")
    add(f"        status, body = self.req(\"POST\", \"{base}/\" + view[\"id\"], body={{}})")
    add("        self.assertEqual(status, 405)")
    add("        self.assertEqual(body, {\"error\": \"method not allowed\"})")
    add(f"        status, body = self.req(\"DELETE\", \"{base}\")")
    add("        self.assertEqual(status, 405)")
    add(f"        status, _ = self.req(\"POST\", \"{base}\", raw=b\"{{{{not json\")")
    add("        self.assertEqual(status, 400)")
    add("        bad = dict(PAYLOAD_1); bad[\"no_such_field\"] = 1")
    add(f"        status, _ = self.req(\"POST\", \"{base}\", body=bad)")
    add("        self.assertEqual(status, 400)")
    for f in defn.unique_fields():
        add(f"        dupe = dict(PAYLOAD_2); dupe[\"{f.name}\"] = PAYLOAD_1[\"{f.name}\"]")
        add(f"        status, _ = self.req(\"POST\", \"{base}\", body=dupe)")
        add("        self.assertEqual(status, 409)")
    add("")
    # filters over HTTP (cap 2)
    for flt in list(defn.list_spec.filters)[:2]:
        add(f"    def test_http_filter_{flt.param}(self):")
        fld = defn.field(flt.field)
        add("        one = dict(PAYLOAD_1)")
        add("        two = dict(PAYLOAD_2)")
        if flt.match == "eq":
            if fld.type == "enum":
                other = fld.choices[1] if len(fld.choices) > 1 else fld.choices[0]
                add(f"        two[\"{flt.field}\"] = {other!r}")
                qval = f"PAYLOAD_1[\"{flt.field}\"]"
            elif fld.type == "bool":
                add(f"        two[\"{flt.field}\"] = not PAYLOAD_1[\"{flt.field}\"]")
                qval = f"str(PAYLOAD_1[\"{flt.field}\"]).lower()"
            else:
                add(f"        two[\"{flt.field}\"] = str(PAYLOAD_1[\"{flt.field}\"]) + \"-other\"")
                qval = f"PAYLOAD_1[\"{flt.field}\"]"
            add(f"        _, v1 = self.req(\"POST\", \"{base}\", body=one)")
            add(f"        _, v2 = self.req(\"POST\", \"{base}\", body=two)")
            add(f"        q = urllib.parse.urlencode({{\"{flt.param}\": {qval}}})")
            add(f"        status, listing = self.req(\"GET\", \"{base}?\" + q)")
            add("        self.assertEqual(status, 200)")
            add(f"        self.assertEqual([r[\"id\"] for r in listing[\"{defn.resource_plural}\"]], [v1[\"id\"]])")
        elif flt.match == "substring":
            add(f"        one[\"{flt.field}\"] = \"zzq-{short} marker\"")
            add(f"        _, v1 = self.req(\"POST\", \"{base}\", body=one)")
            add(f"        _, v2 = self.req(\"POST\", \"{base}\", body=two)")
            add(f"        q = urllib.parse.urlencode({{\"{flt.param}\": \"ZZQ\"}})")
            add(f"        status, listing = self.req(\"GET\", \"{base}?\" + q)")
            add("        self.assertEqual(status, 200)")
            add(f"        self.assertEqual([r[\"id\"] for r in listing[\"{defn.resource_plural}\"]], [v1[\"id\"]])")
        elif flt.match == "contains_field":
            add(f"        one[\"{flt.field}\"] = [\"zzqtag-{short}\"]")
            add(f"        two[\"{flt.field}\"] = [\"other-{short}\"]")
            add(f"        _, v1 = self.req(\"POST\", \"{base}\", body=one)")
            add(f"        _, v2 = self.req(\"POST\", \"{base}\", body=two)")
            add(f"        q = urllib.parse.urlencode({{\"{flt.param}\": \"zzqtag-{short}\"}})")
            add(f"        status, listing = self.req(\"GET\", \"{base}?\" + q)")
            add("        self.assertEqual(status, 200)")
            add(f"        self.assertEqual([r[\"id\"] for r in listing[\"{defn.resource_plural}\"]], [v1[\"id\"]])")
        elif flt.match in ("gte", "lte"):
            add(f"        low = dict(PAYLOAD_1)")
            add(f"        high = dict(PAYLOAD_2)")
            add(f"        high[\"{flt.field}\"] = PAYLOAD_1[\"{flt.field}\"] + 10")
            add(f"        _, v1 = self.req(\"POST\", \"{base}\", body=low)")
            add(f"        _, v2 = self.req(\"POST\", \"{base}\", body=high)")
            if flt.match == "gte":
                add(f"        q = urllib.parse.urlencode({{\"{flt.param}\": PAYLOAD_1[\"{flt.field}\"] + 10}})")
                expect = "v2"
            else:
                add(f"        q = urllib.parse.urlencode({{\"{flt.param}\": PAYLOAD_1[\"{flt.field}\"]}})")
                expect = "v1"
            add(f"        status, listing = self.req(\"GET\", \"{base}?\" + q)")
            add("        self.assertEqual(status, 200)")
            add(f"        self.assertEqual([r[\"id\"] for r in listing[\"{defn.resource_plural}\"]], [{expect}[\"id\"]])")
        add("")
    # sort over HTTP
    sf = defn.list_spec.sort_field
    if sf and sf != "created_at":
        fld = defn.field(sf)
        if fld.type in ("int", "float", "str"):
            add("    def test_http_list_sort(self):")
            add("        one = dict(PAYLOAD_1)")
            add("        two = dict(PAYLOAD_2)")
            if fld.type == "str":
                add(f"        one[\"{sf}\"] = \"zzzz-{short}\"")
                add(f"        two[\"{sf}\"] = \"aaaa-{short}\"")
                first, second = "two", "one"
            else:
                add(f"        one[\"{sf}\"] = PAYLOAD_1[\"{sf}\"] + 100")
                add(f"        two[\"{sf}\"] = PAYLOAD_1[\"{sf}\"]")
                first, second = "two", "one"
            if defn.list_spec.sort_order == "desc":
                first, second = second, first
            varname = {"one": "v1", "two": "v2"}
            add(f"        _, v1 = self.req(\"POST\", \"{base}\", body=one)")
            add(f"        _, v2 = self.req(\"POST\", \"{base}\", body=two)")
            add(f"        status, listing = self.req(\"GET\", \"{base}\")")
            add("        self.assertEqual(status, 200)")
            add(f"        ids = [r[\"id\"] for r in listing[\"{defn.resource_plural}\"]]")
            add(f"        self.assertEqual(ids, [{varname[first]}[\"id\"], {varname[second]}[\"id\"]])")
            add("")
    # one action over HTTP (first action)
    if defn.actions:
        a = defn.actions[0]
        add(f"    def test_http_action_{a.name}(self):")
        add(f"        _, view = self.req(\"POST\", \"{base}\", body=dict(PAYLOAD_1))")
        if a.kind == "adjust":
            add(f"        status, after = self.req(\"POST\", \"{base}/\" + view[\"id\"] + \"/{a.name}\", body={{\"delta\": 5}})")
            add(f"        self.assertEqual(after[\"{a.field}\"], view[\"{a.field}\"] + 5)")
        elif a.kind == "vote":
            add(f"        status, after = self.req(\"POST\", \"{base}/\" + view[\"id\"] + \"/{a.name}\", body={{\"index\": 0}})")
            add(f"        self.assertEqual(after[\"{a.counts_field}\"][0], view[\"{a.counts_field}\"][0] + 1)")
        elif a.kind == "transition":
            add(f"        status, after = self.req(\"POST\", \"{base}/\" + view[\"id\"] + \"/{a.name}\", body={{}})")
            add(f"        self.assertEqual(after[\"{a.field}\"], {a.to_value!r})")
            add(f"        status, _ = self.req(\"POST\", \"{base}/\" + view[\"id\"] + \"/{a.name}\", body={{}})")
            add("        self.assertEqual(status, 409)")
        else:  # increment
            add(f"        status, after = self.req(\"POST\", \"{base}/\" + view[\"id\"] + \"/{a.name}\", body={{}})")
            add(f"        self.assertEqual(after[\"{a.field}\"], view[\"{a.field}\"] + 1)")
        if a.kind in ("adjust", "vote", "transition", "increment"):
            add("        self.assertEqual(status, 200)")
        add(f"        status, _ = self.req(\"POST\", \"{base}/{defn.id_prefix}-000099/{a.name}\", body={{\"delta\": 1, \"index\": 0}})")
        add("        self.assertEqual(status, 404)")
        add("")
    # aggregate over HTTP
    if defn.aggregate:
        agg = defn.aggregate
        add("    def test_http_stats(self):")
        add(f"        self.req(\"POST\", \"{base}\", body=dict(PAYLOAD_1))")
        add(f"        status, stats = self.req(\"GET\", \"{base}/{agg.route_suffix}\")")
        add("        self.assertEqual(status, 200)")
        add("        self.assertEqual(stats[\"count\"], 1)")
        if agg.sum_field:
            add(f"        self.assertEqual(stats[\"sum_{agg.sum_field}\"], PAYLOAD_1[\"{agg.sum_field}\"])")
        add("")
    # sentinel roundtrip
    sentinel = defn.test_seed.get("sentinel")
    str_fields = [f for f in defn.writable_fields()
                  if f.type == "str" and not f.format]
    if sentinel and str_fields:
        f0 = str_fields[0]
        add("    def test_http_sentinel_roundtrip(self):")
        add("        payload = dict(PAYLOAD_1)")
        add(f"        payload[\"{f0.name}\"] = {sentinel!r}")
        add(f"        status, view = self.req(\"POST\", \"{base}\", body=payload)")
        add("        self.assertEqual(status, 201)")
        add(f"        self.assertEqual(view[\"{f0.name}\"], {sentinel!r})")
        add("")
    # latency (mutated variants only)
    if defn.latency:
        lat = defn.latency
        add("    def test_http_latency_clause(self):")
        add(f"        for i in range(1, {lat.seed_records} + 1):")
        add("            payload = dict(PAYLOAD_1)")
        for f in defn.unique_fields():
            if f.type == "str" and f.format == "email":
                add(f"            payload[\"{f.name}\"] = f\"{short}{{i}}@example.com\"")
            elif f.type == "str" and (f.format == "url" or f.name == "url"):
                add(f"            payload[\"{f.name}\"] = f\"https://example.com/{short}/{{i}}\"")
            elif f.type == "str":
                add(f"            payload[\"{f.name}\"] = PAYLOAD_1[\"{f.name}\"] + \"-\" + str(i)")
            elif f.type == "int":
                add(f"            payload[\"{f.name}\"] = PAYLOAD_1[\"{f.name}\"] + i")
        add("            self.store.create(payload)")
        add(f"        for _ in range({lat.requests}):")
        add("            started = time.time()")
        add(f"            status, listing = self.req(\"GET\", \"{base}\")")
        add("            elapsed_ms = (time.time() - started) * 1000.0")
        add("            self.assertEqual(status, 200)")
        add(f"            self.assertEqual(len(listing[\"{defn.resource_plural}\"]), {lat.seed_records})")
        add(f"            self.assertLess(elapsed_ms, {lat.max_ms})")
        add("")
    add("")
    add("if __name__ == \"__main__\":")
    add("    unittest.main()")
    add("")
    return "\n".join(L)
