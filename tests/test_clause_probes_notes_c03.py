"""S5 (Track M, 2026-12-22): behavioural probes for clause C03 (bulk create).

Track L's diagnosis (Head 2): C03 was the only clause family with
zero behavioural probes, so the missing-title KeyError in
store.py's create_many (``item["title"]``) stayed invisible in-loop
for 12 oracle runs — the gate's hidden suite scored it 16/17 every
time (error, never failure) while no re-plan brief ever mentioned
it. S5 adds two flows in the C01/C02/C04 style: bulk_create_store
(create_many success, all-or-nothing, the spec's bad-shape
enumeration at the store seam) and bulk_create_http (POST
/notes/bulk bad shapes must answer 400 with the connection alive).

These tests pin the discrimination the diagnosis prescribed: the
probe FAILS against the run-70 shape (subscript title extraction —
KeyError at the store seam, a dropped connection over HTTP) and
PASSES against the run-84 shape (presence-checked extraction
raising InvalidNote). The fixtures below are minimal notes trees
carrying exactly the two create_many variants.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.contract_clauses import run_contract_probes

C03_CLAUSE = [
    {"id": "C03-3-bulk-create", "spec": "freetalon/notes/CHANGE_REQUEST.md",
     "heading": "3. Bulk create", "declared_files": [], "method_surface": True},
]

GOOD_STORE = r'''
import json, os, re, tempfile, threading, time
from pathlib import Path

class NoteError(Exception): pass
class InvalidNote(NoteError, ValueError): pass
class NoteNotFound(NoteError): pass
class StoreCorruptError(NoteError): pass
_TAG = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")

def _clean_tags(tags):
    if tags is None: return []
    if not isinstance(tags, list): raise InvalidNote("tags must be a list")
    out = []
    for t in tags:
        if not isinstance(t, str): raise InvalidNote("tag must be a string")
        n = t.strip().lower()
        if not _TAG.match(n): raise InvalidNote("bad tag")
        if n not in out: out.append(n)
    if len(out) > 10: raise InvalidNote("too many tags")
    return out

def _clean_title(v):
    if not isinstance(v, str): raise InvalidNote("title")
    v = v.strip()
    if not v or len(v) > 200: raise InvalidNote("title")
    return v

def _clean_body(v):
    if not isinstance(v, str): raise InvalidNote("body")
    return v.strip()

class NoteStore:
    def __init__(self, path, now_fn=time.time):
        self._path = Path(path); self._now = now_fn
        self._lock = threading.Lock(); self._next_id = 1; self._notes = {}
        if self._path.exists():
            data = json.loads(self._path.read_text())
            self._next_id = int(data["next_id"]); self._notes = dict(data["notes"])
            for n in self._notes.values(): n.setdefault("tags", [])
    def _save(self):
        self._path.write_text(json.dumps(
            {"version": 1, "next_id": self._next_id, "notes": self._notes},
            sort_keys=True))
    def _view(self, n): return dict(n)
    def create(self, title, body="", tags=None):
        title = _clean_title(title); body = _clean_body(body); tags = _clean_tags(tags)
        with self._lock:
            nid = f"note-{self._next_id:06d}"; self._next_id += 1
            note = {"id": nid, "title": title, "body": body,
                    "created_at": self._now(), "updated_at": self._now(), "tags": tags}
            self._notes[nid] = note; self._save(); return self._view(note)
    def create_many(self, items):
        if not isinstance(items, list) or not items:
            raise InvalidNote("items must be a non-empty list")
        if len(items) > 50: raise InvalidNote("too many items")
        cleaned = []
        for item in items:
            if not isinstance(item, dict): raise InvalidNote("item must be an object")
            title = _clean_title(item.get("title"))
            cleaned.append((title, _clean_body(item.get("body", "")),
                            _clean_tags(item.get("tags"))))
        return [self.create(t, b, tags) for t, b, tags in cleaned]
    def get(self, note_id):
        n = self._notes.get(note_id)
        if n is None: raise NoteNotFound(note_id)
        return self._view(n)
    def list_notes(self, tag=None):
        return [self._view(n) for n in sorted(self._notes.values(), key=lambda n: n["id"])]
    def update(self, note_id, title=None, body=None, tags=None):
        note = self._notes.get(note_id)
        if note is None: raise NoteNotFound(note_id)
        if title is not None: note["title"] = _clean_title(title)
        return self._view(note)
    def delete(self, note_id):
        if note_id not in self._notes: raise NoteNotFound(note_id)
        del self._notes[note_id]; self._save()
'''

# The run-70 shape: subscript extraction — a missing title raises
# KeyError, which is not InvalidNote, so the bulk handler (which
# catches only InvalidNote) dies on it.
BUGGY_STORE = GOOD_STORE.replace(
    'title = _clean_title(item.get("title"))',
    'title = _clean_title(item["title"])',
)

GOOD_SERVER = r'''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from .store import InvalidNote, NoteNotFound

class _H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    def log_message(self, fmt, *args): pass
    def _send(self, status, obj):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(status); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body))); self.end_headers()
        if body: self.wfile.write(body)
    def _read(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        if not raw: return {}
        return json.loads(raw)
    def do_GET(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts == ["notes"]:
            return self._send(200, {"notes": self.server.store.list_notes()})
        if len(parts) == 2 and parts[0] == "notes":
            try: return self._send(200, self.server.store.get(parts[1]))
            except NoteNotFound: return self._send(404, {"error": "not found"})
        return self._send(404, {"error": "not found"})
    def do_POST(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts == ["notes", "bulk"]:
            body = self._read()
            if not isinstance(body, dict) or not isinstance(body.get("notes"), list):
                return self._send(400, {"error": "invalid bulk"})
            try: views = self.server.store.create_many(body["notes"])
            except InvalidNote: return self._send(400, {"error": "invalid note"})
            return self._send(201, {"notes": views})
        if parts == ["notes"]:
            body = self._read()
            try: note = self.server.store.create(body.get("title"), body.get("body", ""), tags=body.get("tags"))
            except InvalidNote: return self._send(400, {"error": "invalid note"})
            return self._send(201, note)
        if len(parts) == 2 and parts[0] == "notes":
            return self._send(405, {"error": "method not allowed"})
        return self._send(404, {"error": "not found"})
    def do_DELETE(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if len(parts) == 2 and parts[0] == "notes":
            try: self.server.store.delete(parts[1])
            except NoteNotFound: return self._send(404, {"error": "not found"})
            return self._send(204, None)
        return self._send(404, {"error": "not found"})

class _S(ThreadingHTTPServer):
    daemon_threads = True; allow_reuse_address = True
    def __init__(self, address, store): super().__init__(address, _H); self.store = store

def make_server(store, host="127.0.0.1", port=0): return _S((host, port), store)
'''

INIT = "from .store import InvalidNote, NoteError, NoteNotFound, NoteStore, StoreCorruptError\n"


def _tree(root: Path, store_src: str, server_src: str) -> None:
    pkg = root / "freetalon" / "notes"
    pkg.mkdir(parents=True)
    (root / "freetalon" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text(INIT, encoding="utf-8")
    (pkg / "store.py").write_text(store_src, encoding="utf-8")
    (pkg / "server.py").write_text(server_src, encoding="utf-8")


class C03ProbeCase(unittest.TestCase):
    def run_probes(self, store_src, server_src=GOOD_SERVER):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        _tree(root, store_src, server_src)
        records = run_contract_probes(C03_CLAUSE, root)
        return [r for r in records if r.get("probe") == "notes_behavior"]


class TestC03BulkProbes(C03ProbeCase):
    def test_c03_passes_on_run84_shape(self):
        records = self.run_probes(GOOD_STORE)
        self.assertEqual(
            {r["flow"] for r in records}, {"bulk_create_store", "bulk_create_http"}
        )
        self.assertTrue(all(r["ok"] for r in records), records)

    def test_c03_fails_on_run70_shape(self):
        records = self.run_probes(BUGGY_STORE)
        self.assertEqual(
            {r["flow"] for r in records}, {"bulk_create_store", "bulk_create_http"}
        )
        self.assertTrue(all(not r["ok"] for r in records), records)
        details = " ".join(r["detail"] for r in records)
        # The failure names the mechanism, at both seams.
        self.assertIn("KeyError", details)
        self.assertIn("closed the connection", details)

    def test_c03_fails_when_store_missing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        records = run_contract_probes(C03_CLAUSE, Path(tmp.name))
        c03 = [r for r in records if r.get("probe") == "notes_behavior"]
        self.assertTrue(c03)
        self.assertTrue(all(not r["ok"] for r in c03), c03)


if __name__ == "__main__":
    unittest.main()
