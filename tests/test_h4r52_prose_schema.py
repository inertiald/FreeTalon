"""H4-R5-2: prose record-schema fallback + change-variant probes.

Diagnosis: stewbert/tracking/h4r5-diagnosis-2026-12-31.md slice
R5-2. _record_schema recognised only a markdown field table, so
prose-pinned brownfield packages (observatory, pitchledger)
compiled no POST probes at all. The spec texts below are the
r3/t3 package texts verbatim.
"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from freetalon.orchestrator import tool_loop

R3_CONTRACT = """# Observatory dome service — baseline contract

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

R3_CHANGE = """# Observatory dome service — change request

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

T3_CONTRACT = """# Campground pitch ledger service — baseline contract

The baseline service in `freetalon/pitchledger/`:
`store.py` providing `PitchLedgerStore` and `server.py` providing
`make_server`. Standard library only.

Exceptions in store.py: `PitchLedgerError(Exception)` base with
`InvalidPitch`, `PitchNotFound`, `DuplicatePitch` and
`StoreCorruptError` subclasses.

A record has exactly the keys `id`, `pitch`,
`nights`, `created_at`, `updated_at`. Ids are
`pl-NNNNNN` (zero-padded 6-digit counter from 1,
persisted, never reused). `pitch` is a required string,
stored stripped, non-empty, at most 80 chars, unique (duplicates
raise `DuplicatePitch`). `nights` is a required integer at
least 0 (bools are not ints). Unknown keys, missing fields and
rule violations raise `InvalidPitch`; unknown ids raise
`PitchNotFound`.

`PitchLedgerStore(path, now_fn=None)` persists to a single version-1
JSON file written atomically with mode 0600; the clock seam is
`now_fn` (default `time.time`). Methods: `create(data)`,
`get(id)`, `list_all()` (all records sorted by id), `delete(id)`.
Returned dicts are copies.

HTTP: `make_server(store, host, port)` returns a
ThreadingHTTPServer. `POST /pitches` -> 201,
`GET /pitches` -> 200 `{"items": [...]}`,
`GET /pitches/<id>` -> 200/404,
`DELETE /pitches/<id>` -> 204/404. Errors carry
`{"error": "<message>"}`: validation 400, not-found 404,
duplicate 409.
"""

T3_CHANGE = """# Campground pitch ledger service — change request

Apply this change to the shipped baseline in
`freetalon/pitchledger/` (baseline behaviour is pinned by the
baseline's own CONTRACT.md, which ships in the package). Where
this file and the baseline contract disagree, this file wins for
the behaviours it names; every baseline behaviour it does not
name keeps working unchanged, including reading store files
written by the baseline version.

1. Records gain an `field` field: string, optional,
   default `""`, at most 80 chars; a wrong type raises
   `InvalidPitch`.
2. Records gain an `rate_cents` field: integer, optional,
   default 0, at least 0; bools are not ints.
3. Records gain a computed `total` field equal to
   `rate_cents * nights`, fixed at create time.
4. Records gain a read-only `checkins` field starting
   at 0, and a store operation `checkin(id)` that
   increments it by one, refreshes `updated_at`, persists and
   returns a copy; unknown id raises `PitchNotFound`. Creating a
   record with `checkins` or `total` in the body is an
   unknown/read-only key and raises `InvalidPitch`.
5. `list_all` gains an `field` filter:
   `list_all(field="<text>")` returns only records
   whose `field` contains the text (case-insensitive
   substring). Called with no arguments it returns all records
   sorted by id, as before.
6. HTTP: create accepts the new fields and returns the full new
   record shape; a new route
   `POST /pitches/<id>/checkin` returns 200 with
   the updated record (404 for an unknown id). All baseline
   routes, codes and error bodies are unchanged.
7. Baseline store files (records without the new fields) must
   still load: missing new fields read back as their defaults
   (`field` `""`, `rate_cents` 0, `checkins`
   0, `total` 0).
"""


def _sources(contract, change, pkg):
    return [(f"freetalon/{pkg}/CONTRACT.md", contract),
            (f"freetalon/{pkg}/CHANGE_REQUEST.md", change)]


R3_SOURCES = _sources(R3_CONTRACT, R3_CHANGE, "observatory")
T3_SOURCES = _sources(T3_CONTRACT, T3_CHANGE, "pitchledger")

BASE_OBS_STORE = '''
import json, os, time
class ObservatoryError(Exception): pass
class InvalidDome(ObservatoryError): pass
class DomeNotFound(ObservatoryError): pass
class DuplicateDome(ObservatoryError): pass
class StoreCorruptError(ObservatoryError): pass
class ObservatoryStore:
    def __init__(self, path, now_fn=None):
        self.path = path; self.now_fn = now_fn or time.time
        self._next = 1; self._records = {}
        if os.path.exists(path):
            d = json.load(open(path)); self._next = d["next"]
            self._records = {r["id"]: r for r in d["records"]}
    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"version": 1, "next": self._next,
                       "records": [self._records[k] for k in sorted(self._records)]}, f)
        os.chmod(tmp, 0o600); os.replace(tmp, self.path)
    def create(self, data):
        if (not isinstance(data, dict) or set(data) != {"dome", "sessions"}):
            raise InvalidDome("keys")
        dome, sessions = data["dome"], data["sessions"]
        if not isinstance(dome, str) or not dome.strip() or len(dome.strip()) > 80:
            raise InvalidDome("dome")
        if isinstance(sessions, bool) or not isinstance(sessions, int) or sessions < 0:
            raise InvalidDome("sessions")
        if any(r["dome"] == dome.strip() for r in self._records.values()):
            raise DuplicateDome(dome)
        rid = "ob-%06d" % self._next; self._next += 1; now = self.now_fn()
        rec = {"id": rid, "dome": dome.strip(), "sessions": sessions,
               "created_at": now, "updated_at": now}
        self._records[rid] = rec; self._save(); return dict(rec)
    def get(self, rid):
        if rid not in self._records: raise DomeNotFound(rid)
        return dict(self._records[rid])
    def list_all(self):
        return [dict(self._records[k]) for k in sorted(self._records)]
    def delete(self, rid):
        if rid not in self._records: raise DomeNotFound(rid)
        del self._records[rid]; self._save()
'''

BASE_OBS_SERVER = '''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from freetalon.observatory.store import DomeNotFound, DuplicateDome, InvalidDome

def make_server(store, host="127.0.0.1", port=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def _send(self, status, payload):
            raw = json.dumps(payload).encode() if payload is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw: self.wfile.write(raw)
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/domes":
                return self._send(200, {"items": store.list_all()})
            if path.startswith("/domes/"):
                try: return self._send(200, store.get(path[7:]))
                except DomeNotFound: return self._send(404, {"error": "not found"})
            return self._send(404, {"error": "not found"})
        def do_POST(self):
            path = self.path.split("?")[0]
            if path != "/domes":
                return self._send(404, {"error": "not found"})
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try: body = json.loads(raw.decode() or "null")
            except ValueError: return self._send(400, {"error": "invalid"})
            try: return self._send(201, store.create(body))
            except DuplicateDome: return self._send(409, {"error": "duplicate"})
            except InvalidDome: return self._send(400, {"error": "invalid"})
        def do_DELETE(self):
            path = self.path.split("?")[0]
            if path.startswith("/domes/"):
                try:
                    store.delete(path[7:]); return self._send(204, None)
                except DomeNotFound: return self._send(404, {"error": "not found"})
            return self._send(404, {"error": "not found"})
    return ThreadingHTTPServer((host, port), Handler)
'''

GOOD_PITCH_STORE = '''
import json, os, time
class PitchLedgerError(Exception): pass
class InvalidPitch(PitchLedgerError): pass
class PitchNotFound(PitchLedgerError): pass
class DuplicatePitch(PitchLedgerError): pass
class StoreCorruptError(PitchLedgerError): pass
class PitchLedgerStore:
    def __init__(self, path, now_fn=None):
        self.path = path; self.now_fn = now_fn or time.time
        self._next = 1; self._records = {}
        if os.path.exists(path):
            d = json.load(open(path)); self._next = d["next"]
            self._records = {r["id"]: r for r in d["records"]}
    def _save(self):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"version": 1, "next": self._next,
                       "records": [self._records[k] for k in sorted(self._records)]}, f)
        os.chmod(tmp, 0o600); os.replace(tmp, self.path)
    def create(self, data):
        if (not isinstance(data, dict)
                or set(data) - {"pitch", "nights", "field", "rate_cents"}
                or "pitch" not in data or "nights" not in data):
            raise InvalidPitch("keys")
        pitch, nights = data["pitch"], data["nights"]
        field, rate = data.get("field", ""), data.get("rate_cents", 0)
        if not isinstance(pitch, str) or not pitch.strip() or len(pitch.strip()) > 80:
            raise InvalidPitch("pitch")
        if isinstance(nights, bool) or not isinstance(nights, int) or nights < 0:
            raise InvalidPitch("nights")
        if not isinstance(field, str) or len(field) > 80:
            raise InvalidPitch("field")
        if isinstance(rate, bool) or not isinstance(rate, int) or rate < 0:
            raise InvalidPitch("rate_cents")
        if any(r["pitch"] == pitch.strip() for r in self._records.values()):
            raise DuplicatePitch(pitch)
        rid = "pl-%06d" % self._next; self._next += 1; now = self.now_fn()
        rec = {"id": rid, "pitch": pitch.strip(), "nights": nights,
               "field": field, "rate_cents": rate,
               "total": rate * nights, "checkins": 0,
               "created_at": now, "updated_at": now}
        self._records[rid] = rec; self._save(); return dict(rec)
    def get(self, rid):
        if rid not in self._records: raise PitchNotFound(rid)
        return dict(self._records[rid])
    def list_all(self, field=None):
        recs = [dict(self._records[k]) for k in sorted(self._records)]
        if field is not None:
            recs = [r for r in recs if field.lower() in r["field"].lower()]
        return recs
    def delete(self, rid):
        if rid not in self._records: raise PitchNotFound(rid)
        del self._records[rid]; self._save()
    def checkin(self, rid):
        if rid not in self._records: raise PitchNotFound(rid)
        rec = self._records[rid]; rec["checkins"] += 1
        rec["updated_at"] = self.now_fn(); self._save(); return dict(rec)
'''

GOOD_PITCH_SERVER = '''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from freetalon.pitchledger.store import DuplicatePitch, InvalidPitch, PitchNotFound

def make_server(store, host="127.0.0.1", port=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args): pass
        def _send(self, status, payload):
            raw = json.dumps(payload).encode() if payload is not None else b""
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            if raw: self.wfile.write(raw)
        def do_GET(self):
            path = self.path.split("?")[0]
            if path == "/pitches":
                return self._send(200, {"items": store.list_all()})
            if path.startswith("/pitches/"):
                try: return self._send(200, store.get(path[9:]))
                except PitchNotFound: return self._send(404, {"error": "not found"})
            return self._send(404, {"error": "not found"})
        def do_POST(self):
            path = self.path.split("?")[0]
            if path.startswith("/pitches/") and path.endswith("/checkin"):
                rid = path[9:-len("/checkin")]
                try: return self._send(200, store.checkin(rid))
                except PitchNotFound: return self._send(404, {"error": "not found"})
            if path != "/pitches":
                return self._send(404, {"error": "not found"})
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            try: body = json.loads(raw.decode() or "null")
            except ValueError: return self._send(400, {"error": "invalid"})
            try: return self._send(201, store.create(body))
            except DuplicatePitch: return self._send(409, {"error": "duplicate"})
            except InvalidPitch: return self._send(400, {"error": "invalid"})
        def do_DELETE(self):
            path = self.path.split("?")[0]
            if path.startswith("/pitches/"):
                try:
                    store.delete(path[9:]); return self._send(204, None)
                except PitchNotFound: return self._send(404, {"error": "not found"})
            return self._send(404, {"error": "not found"})
    return ThreadingHTTPServer((host, port), Handler)
'''


def _run_plan(root, pkg, store_src, server_src, store_class, plan):
    pkg_dir = root / "freetalon" / pkg
    pkg_dir.mkdir(parents=True)
    (root / "freetalon" / "__init__.py").write_text("")
    (pkg_dir / "__init__.py").write_text("")
    (pkg_dir / "store.py").write_text(store_src)
    (pkg_dir / "server.py").write_text(server_src)
    config = {
        "worktree": str(root),
        "server_module": f"freetalon.{pkg}.server",
        "factory": "make_server",
        "store_module": f"freetalon.{pkg}.store",
        "store_class": store_class,
        "probes": plan["probes"],
    }
    cfg_path = root / "probe-config.json"
    cfg_path.write_text(json.dumps(config))
    runner_path = root / "probe_runner.py"
    runner_path.write_text(tool_loop._PROBE_RUNNER_SOURCE)
    proc = subprocess.run(
        [sys.executable, str(runner_path), str(cfg_path)],
        capture_output=True, text=True, timeout=120)
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


class ProseSchemaTests(unittest.TestCase):
    def test_r3_prose_schema(self):
        schema = tool_loop._record_schema(R3_SOURCES)
        self.assertIsNotNone(schema)
        by_name = {e["name"]: e for e in schema}
        self.assertTrue(by_name["dome"]["required"])
        self.assertEqual(by_name["dome"]["rule"], "string")
        self.assertTrue(by_name["sessions"]["required"])
        self.assertEqual(by_name["sessions"]["rule"], "integer")
        self.assertEqual(by_name["wing"]["default"], "")
        self.assertEqual(by_name["capacity"]["default"], 0)
        self.assertEqual(by_name["total"]["computed_expr"],
                         "capacity * sessions")
        self.assertEqual(by_name["alignments"]["initial"], 0)

    def test_t3_prose_schema(self):
        schema = tool_loop._record_schema(T3_SOURCES)
        self.assertIsNotNone(schema)
        by_name = {e["name"]: e for e in schema}
        self.assertTrue(by_name["pitch"]["required"])
        self.assertTrue(by_name["nights"]["required"])
        self.assertEqual(by_name["total"]["computed_expr"],
                         "rate_cents * nights")
        self.assertEqual(by_name["checkins"]["initial"], 0)
        self.assertIn("field", by_name)
        self.assertIn("rate_cents", by_name)

    def test_no_table_no_prose_keys_sentence_is_none(self):
        sources = [("SPEC.md", "# Thing\n\nNo record shape here.\n")]
        self.assertIsNone(tool_loop._record_schema(sources))

    def test_table_contract_unchanged_no_change_fields(self):
        spec = ("| field | required | rule |\n"
                "|-------|----------|------|\n"
                "| `name` | yes | string |\n")
        schema = tool_loop._record_schema([("SPEC.md", spec)])
        self.assertEqual([e["name"] for e in schema], ["name"])
        self.assertFalse(any(e.get("change") for e in schema))
        self.assertIsNone(
            tool_loop._synthesize_change_record(
                schema, {"name": "probe"}))


class CompileProbesTests(unittest.TestCase):
    def _check(self, sources, create_path, action_path):
        plan = tool_loop._compile_probes(sources, [])
        self.assertEqual(plan["skipped"], [])
        posts = [p for p in plan["probes"]
                 if p["method"] == "POST"
                 and p["kind"] == "route_success"]
        create = [p for p in posts if p["path"] == create_path
                  and not p.get("change_variant")]
        variant = [p for p in posts if p.get("change_variant")]
        action = [p for p in posts if p.get("seeded_id")]
        self.assertEqual(len(create), 1)
        self.assertEqual(len(variant), 1)
        self.assertEqual(len(action), 1)
        self.assertEqual(action[0]["seeded_path"], action_path)
        self.assertEqual(action[0]["expect_status"], 200)
        return plan, variant[0], action[0]

    def test_r3_probes(self):
        _plan, variant, action = self._check(
            R3_SOURCES, "/domes", "/domes/<id>/align")
        self.assertEqual(variant["body"]["data"]["wing"], "probe")
        self.assertEqual(variant["body"]["data"]["capacity"], 2)
        self.assertEqual(variant["expect_values"]["total"], 6)
        self.assertEqual(variant["expect_values"]["alignments"], 0)
        self.assertEqual(action["expect_values"], {"alignments": 1})

    def test_t3_probes(self):
        _plan, variant, action = self._check(
            T3_SOURCES, "/pitches", "/pitches/<id>/checkin")
        self.assertEqual(variant["body"]["data"]["field"], "probe")
        self.assertEqual(variant["body"]["data"]["rate_cents"], 2)
        self.assertEqual(variant["expect_values"]["total"], 6)
        self.assertEqual(action["expect_values"], {"checkins": 1})


class RunnerShapeTests(unittest.TestCase):
    def test_new_probes_fail_on_r3_untouched_baseline(self):
        plan = tool_loop._compile_probes(R3_SOURCES, [])
        with tempfile.TemporaryDirectory() as tmp:
            out = _run_plan(Path(tmp), "observatory", BASE_OBS_STORE,
                            BASE_OBS_SERVER, "ObservatoryStore", plan)
        self.assertTrue(out["construction"]["ok"], out["construction"])
        by_id = {r["id"]: r for r in out["results"]}
        variant = next(p for p in plan["probes"]
                       if p.get("change_variant"))
        action = next(p for p in plan["probes"]
                      if p.get("seeded_id") and p["method"] == "POST")
        create = next(p for p in plan["probes"]
                      if p["method"] == "POST"
                      and p["kind"] == "route_success"
                      and not p.get("change_variant")
                      and not p.get("seeded_id"))
        self.assertEqual(by_id[create["id"]]["outcome"], "pass")
        self.assertEqual(by_id[variant["id"]]["outcome"], "fail")
        self.assertEqual(by_id[action["id"]]["outcome"], "fail")

    def test_new_probes_pass_on_t3_known_good(self):
        plan = tool_loop._compile_probes(T3_SOURCES, [])
        with tempfile.TemporaryDirectory() as tmp:
            out = _run_plan(Path(tmp), "pitchledger", GOOD_PITCH_STORE,
                            GOOD_PITCH_SERVER, "PitchLedgerStore", plan)
        self.assertTrue(out["construction"]["ok"], out["construction"])
        failures = [r for r in out["results"]
                    if r["outcome"] != "pass"]
        self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
