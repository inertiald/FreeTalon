"""H4-R5-1: skipped success probes block machinery-submit arming.

Diagnosis: stewbert/tracking/h4r5-diagnosis-2026-12-31.md, slice
R5-1. For prose-spec brownfield tasks _record_schema returns
None, so every POST success probe lands in plan["skipped"]
("no record could be synthesized"), the surviving GET-only
battery is green over the untouched baseline tree, and draw-3
r3 machinery-submitted at turn 9 with files_written {}.

Fix: _arming_threshold returns False when plan["skipped"]
contains any route_success entry. Model self-submit is
unaffected (it never reads _arming_threshold).

Reconciliation with H4-R5-2 (2026-12-31): R5-2's
_prose_record_schema fallback now compiles the r3 prose fixture
for real (its plan has skipped == [] and 6 probes; see
test_r3_prose_fixture_now_compiles_no_skipped_success), so the
r3 prose fixture no longer yields skipped route_success probes
and cannot carry this guard's coverage. The guard itself is
unchanged and still reachable: a record the machinery cannot
synthesize still lands its POST success probe in
plan["skipped"]. The three original guard tests below now use
UNSYNTH_SPEC -- a table contract whose required enum field
(`kind`, rule "exactly one of the kind strings below") names
no vocabulary anywhere in the spec. _synthesize_record
returns None for exactly that shape by design ("the machinery
does not guess a vocabulary"), in both the table path and the
R5-2 prose fallback. A prose shape that still yields skipped
probes (no keys sentence, no field table) is covered
separately in
test_prose_no_keys_fixture_compiles_skipped_success_probes.
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator.tool_loop import (
    ToolLoopRunner,
    _compile_probes,
)

# r3's prose spec texts, verbatim shape (observatory package,
# heldout worktree h4-r3-d458bbd8-run3): records pinned in
# prose sentences, NO markdown field table.
R3_CONTRACT = """# Observatory dome service \u2014 baseline contract

The baseline service in `freetalon/observatory/`:
`store.py` providing `ObservatoryStore` and `server.py` providing
`make_server`. Standard library only.

Exceptions in store.py: `ObservatoryError(Exception)` base with
`InvalidDome`, `DomeNotFound`, `DuplicateDome` and
`StoreCorruptError` subclasses.

A record has exactly the keys `id`, `dome`,
`sessions`, `created_at`, `updated_at`. Ids are
`ob-NNNNNN` (zero-padded 6-digit counter from 1,
persisted, never reused). `dome` is a required string,
stored stripped, non-empty, at most 80 chars, unique (duplicates
raise `DuplicateDome`). `sessions` is a required integer at
least 0 (bools are not ints). Unknown keys, missing fields and
rule violations raise `InvalidDome`; unknown ids raise
`DomeNotFound`.

`ObservatoryStore(path, now_fn=None)` persists to a single version-1
JSON file written atomically with mode 0600; the clock seam is
`now_fn` (default `time.time`). Methods: `create(data)`,
`get(id)`, `list_all()` (all records sorted by id), `delete(id)`.
Returned dicts are copies.

HTTP: `make_server(store, host, port)` returns a
ThreadingHTTPServer. `POST /domes` -> 201,
`GET /domes` -> 200 `{"items": [...]}`,
`GET /domes/<id>` -> 200/404,
`DELETE /domes/<id>` -> 204/404. Errors carry
`{"error": "<message>"}`: validation 400, not-found 404,
duplicate 409.
"""

R3_CHANGE = """# Observatory dome service \u2014 change request

Apply this change to the shipped baseline in
`freetalon/observatory/` (baseline behaviour is pinned by the
baseline's own CONTRACT.md, which ships in the package). Where
this file and the baseline contract disagree, this file wins for
the behaviours it names; every baseline behaviour it does not
name keeps working unchanged, including reading store files
written by the baseline version.

1. Records gain an `wing` field: string, optional,
   default `""`, at most 80 chars; a wrong type raises
   `InvalidDome`.
2. Records gain an `capacity` field: integer, optional,
   default 0, at least 0; bools are not ints.
3. Records gain a computed `total` field equal to
   `capacity * sessions`, fixed at create time.
4. Records gain a read-only `alignments` field starting
   at 0, and a store operation `align(id)` that
   increments it by one, refreshes `updated_at`, persists and
   returns a copy; unknown id raises `DomeNotFound`. Creating a
   record with `alignments` or `total` in the body is an
   unknown/read-only key and raises `InvalidDome`.
5. `list_all` gains an `wing` filter:
   `list_all(wing="<text>")` returns only records
   whose `wing` contains the text (case-insensitive
   substring). Called with no arguments it returns all records
   sorted by id, as before.
6. HTTP: create accepts the new fields and returns the full new
   record shape; a new route
   `POST /domes/<id>/align` returns 200 with
   the updated record (404 for an unknown id). All baseline
   routes, codes and error bodies are unchanged.
7. Baseline store files (records without the new fields) must
   still load: missing new fields read back as their defaults
   (`wing` `""`, `capacity` 0, `alignments`
   0, `total` 0).
"""

# Negative control: a table-contract spec (field table present,
# record synthesizable, POST success probe compiled, nothing
# skipped). Shape follows tests/test_h4a_probe_target.py.
TABLE_SPEC = (
    "# Dome service -- module contract\n"
    "\n"
    "## Records\n"
    "\n"
    "A record is a JSON object with exactly these keys:\n"
    "\n"
    "| field | required | rule |\n"
    "|-------|----------|------|\n"
    "| `name` | yes | string, non-empty |\n"
    "| `size` | yes | an int or float (not a bool), >= 0 |\n"
    "| `kind` | yes | exactly one of the kind strings below |\n"
    "\n"
    "Kind vocabulary (exact strings): `SMALL`, `MEDIUM`, `LARGE`.\n"
    "\n"
    "## Public view\n"
    "\n"
    "| field | type | notes |\n"
    "|-------|------|-------|\n"
    "| `id` | str | prefixed sequence id |\n"
    "| `name` | str | as stored |\n"
    "| `size` | float | as stored |\n"
    "| `kind` | str | one of the kinds |\n"
    "\n"
    "## HTTP API\n"
    "\n"
    "Stdlib http.server. Request bodies are capped at 1024 "
    "bytes (`413` above that); unparseable JSON is `400`. "
    "Responses are JSON.\n"
    "\n"
    "| route | success | errors |\n"
    "|-------|---------|--------|\n"
    "| `GET /health` | `200` | |\n"
    "| `POST /domes` | `201` -> public view | `400` invalid record |\n"
    "| `GET /domes` | `200` | |\n"
    "| `GET /domes/<id>` | `200` -> public view | `404` not found |\n"
    "\n"
    "`POST /domes` takes `{\"record\": {...}}`. A `400` from "
    "`POST /domes` carries `{\"error\": \"invalid record\"}`.\n"
    "\n"
    "Unknown routes -> `404 {\"error\": \"not found\"}`. A known "
    "path with the wrong method -> `405 {\"error\": \"method "
    "not allowed\"}`.\n"
    "\n"
    "Construction: `make_server(store, host, port)` and "
    "`DomeStore(path)`.\n"
)

# Unsynthesizable contract: TABLE_SPEC with the kind vocabulary
# removed. The required `kind` field's rule is "exactly one of
# the kind strings below", but no vocabulary is named anywhere,
# so _synthesize_record returns None and the POST /domes success
# probe is skipped at cd003d8 (and at any tip that does not
# guess an enum vocabulary).
UNSYNTH_SPEC = TABLE_SPEC.replace(
    "Kind vocabulary (exact strings): `SMALL`, `MEDIUM`, `LARGE`.\n"
    "\n", "")

# Prose shape the R5-2 fallback still cannot synthesize: the r3
# contract with its record-keys sentence removed (and no field
# table), so _record_schema / _prose_record_schema return None.
R3_NO_KEYS_CONTRACT = R3_CONTRACT.replace(
    "A record has exactly the keys `id`, `dome`,\n"
    "`sessions`, `created_at`, `updated_at`. ",
    "Records are JSON objects. ")


def _bare_runner(skipped, wire_passed):
    """A runner shell carrying only the state the arming check
    reads (no __init__: no config, worktree, or model needed)."""
    runner = ToolLoopRunner.__new__(ToolLoopRunner)
    runner._probe_last_outcomes = []
    runner._probe_last_passed = wire_passed
    runner._probe_last_failed = 0
    runner._store_probe_last_passed = 0
    runner._store_probe_last_failed = 0
    runner._probe_skipped = skipped
    return runner


class SkippedArmingTests(unittest.TestCase):
    # The three guard tests keep their original names (they are
    # the tests that failed at the cd003d8 fleet gate) but now
    # compile UNSYNTH_SPEC instead of the r3 prose fixture --
    # see the module docstring for why r3 no longer skips.
    def test_r3_prose_fixture_compiles_skipped_success_probes(self):
        plan = _compile_probes([("CONTRACT.md", UNSYNTH_SPEC)], [])
        skipped_success = [
            s for s in plan["skipped"]
            if s.get("kind") == "route_success"]
        self.assertTrue(skipped_success)
        self.assertIn("POST /domes",
                      [s["route"] for s in skipped_success])
        # No compiled route_success probe for the create route:
        # the success surface was skipped, not probed.
        self.assertNotIn(
            ("POST", "/domes"),
            [(p["method"], p["path"]) for p in plan["probes"]
             if p.get("kind") == "route_success"])

    def test_r3_skipped_success_blocks_arming_threshold(self):
        plan = _compile_probes([("CONTRACT.md", UNSYNTH_SPEC)], [])
        n = len(plan["probes"])
        # The r3 terminal shape: the whole surviving battery
        # green (wire n/n, store 0/0) must NOT arm.
        self.assertFalse(ToolLoopRunner._arming_threshold(
            n, 0, 0, 0, skipped=plan["skipped"]))

    def test_r3_skipped_success_blocks_probe_state(self):
        plan = _compile_probes([("CONTRACT.md", UNSYNTH_SPEC)], [])
        runner = _bare_runner(plan["skipped"], len(plan["probes"]))
        self.assertFalse(runner._probe_state_at_threshold())

    def test_r3_prose_fixture_now_compiles_no_skipped_success(self):
        # R5-2 behaviour, locked in: the r3 prose fixture now
        # compiles its POST probes for real, so nothing is
        # skipped and a green battery is not blocked by R5-1.
        plan = _compile_probes(
            [("CONTRACT.md", R3_CONTRACT),
             ("CHANGE_REQUEST.md", R3_CHANGE)], [])
        self.assertEqual(
            [s for s in plan["skipped"]
             if s.get("kind") == "route_success"], [])
        self.assertEqual(plan["skipped"], [])
        self.assertEqual(len(plan["probes"]), 6)
        n = len(plan["probes"])
        self.assertTrue(ToolLoopRunner._arming_threshold(
            n, 0, 0, 0, skipped=plan["skipped"]))

    def test_prose_no_keys_fixture_compiles_skipped_success_probes(self):
        # A prose contract with no record-keys sentence and no
        # field table still yields no schema at cd003d8, so its
        # POST success probe is still skipped and still blocks.
        plan = _compile_probes(
            [("CONTRACT.md", R3_NO_KEYS_CONTRACT),
             ("CHANGE_REQUEST.md", R3_CHANGE)], [])
        skipped_success = [
            s for s in plan["skipped"]
            if s.get("kind") == "route_success"]
        self.assertTrue(skipped_success)
        self.assertIn("POST /domes",
                      [s["route"] for s in skipped_success])
        n = len(plan["probes"])
        self.assertFalse(ToolLoopRunner._arming_threshold(
            n, 0, 0, 0, skipped=plan["skipped"]))

    def test_table_contract_no_skipped_still_arms(self):
        plan = _compile_probes([("CONTRACT.md", TABLE_SPEC)], [])
        self.assertEqual(
            [s for s in plan["skipped"]
             if s.get("kind") == "route_success"], [])
        n = len(plan["probes"])
        self.assertTrue(ToolLoopRunner._arming_threshold(
            n, 0, 0, 0, skipped=plan["skipped"]))
        runner = _bare_runner(plan["skipped"], n)
        self.assertTrue(runner._probe_state_at_threshold())

    def test_non_success_skips_do_not_block(self):
        skipped = [{"kind": "param_invalid", "route": "GET /x",
                    "reason": "n/a"}]
        self.assertTrue(ToolLoopRunner._arming_threshold(
            3, 0, 0, 0, skipped=skipped))
        self.assertTrue(ToolLoopRunner._arming_threshold(3, 0, 0, 0))
        self.assertTrue(ToolLoopRunner._arming_threshold(
            3, 0, 0, 0, skipped=[]))


if __name__ == "__main__":
    unittest.main()
