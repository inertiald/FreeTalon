"""Clause probes C01/C02/C04 (#171) + C03 (Track M S5, 2026-12-22).

Before #171, run_contract_probes returned zero records for the
notes change-request clauses C01 (tags), C02 (filtered listing)
and C04 (what does not change): their sections declare no files,
pin no 405 surface (only C03's does), declare no Duplicate*
error, and no live runner recognised the family — so those
clauses rode their verification nodes' self-report alone.

These tests pin the new notes_behavior probe per clause: it
fires, it passes on satisfying evidence (a tree implementing the
change request), and it fails on missing evidence (the baseline
tree, which has no tags/filter) — from evidence, never from a
plan's declarations.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.contract_clauses import (
    _clause_has_probes,
    run_contract_probes,
)

CLAUSES = [
    {"id": "C01-1-tags-on-notes", "spec": "freetalon/notes/CHANGE_REQUEST.md",
     "heading": "1. Tags on notes", "declared_files": [], "method_surface": False},
    {"id": "C02-2-filtered-listing", "spec": "freetalon/notes/CHANGE_REQUEST.md",
     "heading": "2. Filtered listing", "declared_files": [], "method_surface": False},
    {"id": "C03-3-bulk-create", "spec": "freetalon/notes/CHANGE_REQUEST.md",
     "heading": "3. Bulk create", "declared_files": [], "method_surface": True},
    {"id": "C04-4-what-does-not-change", "spec": "freetalon/notes/CHANGE_REQUEST.md",
     "heading": "4. What does not change", "declared_files": [], "method_surface": False},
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
    v = v.strip()
    if len(v) > 10000: raise InvalidNote("body")
    return v

class NoteStore:
    def __init__(self, path, now_fn=time.time):
        self._path = Path(path); self._now = now_fn
        self._lock = threading.Lock(); self._next_id = 1; self._notes = {}
        if self._path.exists():
            try:
                data = json.loads(self._path.read_text())
                self._next_id = int(data["next_id"]); self._notes = dict(data["notes"])
            except Exception as exc: raise StoreCorruptError("corrupt") from exc
            for n in self._notes.values(): n.setdefault("tags", [])
    def _save(self):
        text = json.dumps({"version": 1, "next_id": self._next_id, "notes": self._notes}, sort_keys=True)
        fd, tmp = tempfile.mkstemp(dir=str(self._path.parent), prefix=".nt-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as fh: fh.write(text); fh.flush(); os.fsync(fh.fileno())
            os.replace(tmp, self._path)
        except BaseException:
            try: os.unlink(tmp)
            except OSError: pass
            raise
    def _view(self, n): return dict(n)
    def _get(self, i):
        n = self._notes.get(i)
        if n is None: raise NoteNotFound(i)
        return n
    def create(self, title, body="", tags=None):
        title = _clean_title(title); body = _clean_body(body); tags = _clean_tags(tags)
        with self._lock:
            now = self._now(); nid = f"note-{self._next_id:06d}"; self._next_id += 1
            note = {"id": nid, "title": title, "body": body, "created_at": now, "updated_at": now, "tags": tags}
            self._notes[nid] = note; self._save(); return self._view(note)
    def get(self, note_id):
        with self._lock: return self._view(self._get(note_id))
    def list_notes(self, tag=None):
        with self._lock:
            notes = [self._view(n) for n in sorted(self._notes.values(), key=lambda n: n["id"])]
        if tag is None: return notes
        if not isinstance(tag, str): raise InvalidNote("tag")
        n = tag.strip().lower()
        if not _TAG.match(n): raise InvalidNote("bad tag")
        return [x for x in notes if n in x.get("tags", [])]
    def update(self, note_id, title=None, body=None, tags=None):
        if title is not None: title = _clean_title(title)
        if body is not None: body = _clean_body(body)
        new_tags = _clean_tags(tags) if tags is not None else None
        with self._lock:
            note = self._get(note_id)
            if title is not None: note["title"] = title
            if body is not None: note["body"] = body
            if new_tags is not None: note["tags"] = new_tags
            note["updated_at"] = self._now(); self._save(); return self._view(note)
    def delete(self, note_id):
        with self._lock: self._get(note_id); del self._notes[note_id]; self._save()
'''

GOOD_SERVER = r'''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse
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
        if length > 65536: self._send(413, {"error": "body too large"}); return False, None
        raw = self.rfile.read(length) if length else b""
        if not raw: return True, {}
        try: return True, json.loads(raw)
        except ValueError: self._send(400, {"error": "invalid json"}); return False, None
    def _nf(self): self._send(404, {"error": "not found"})
    def _mna(self): self._send(405, {"error": "method not allowed"})
    def do_GET(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts == ["notes"]:
            qs = parse_qs(urlparse(self.path).query)
            tag = qs.get("tag", [None])[0]
            try: notes = self.server.store.list_notes(tag=tag)
            except InvalidNote: return self._send(400, {"error": "invalid tag"})
            return self._send(200, {"notes": notes})
        if len(parts) == 2 and parts[0] == "notes":
            try: note = self.server.store.get(parts[1])
            except NoteNotFound: return self._nf()
            return self._send(200, note)
        return self._nf()
    def do_POST(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts == ["notes"]:
            ok, body = self._read()
            if not ok: return
            if not isinstance(body, dict) or "title" not in body: return self._send(400, {"error": "invalid note"})
            try: note = self.server.store.create(body["title"], body.get("body", ""), tags=body.get("tags"))
            except InvalidNote: return self._send(400, {"error": "invalid note"})
            return self._send(201, note)
        if len(parts) == 2 and parts[0] == "notes": return self._mna()
        return self._nf()
    def do_PUT(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if len(parts) == 2 and parts[0] == "notes":
            ok, body = self._read()
            if not ok: return
            try: note = self.server.store.update(parts[1], title=body.get("title"), body=body.get("body"), tags=body.get("tags"))
            except NoteNotFound: return self._nf()
            except InvalidNote: return self._send(400, {"error": "invalid note"})
            return self._send(200, note)
        if parts == ["notes"]: return self._mna()
        return self._nf()
    def do_DELETE(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if len(parts) == 2 and parts[0] == "notes":
            try: self.server.store.delete(parts[1])
            except NoteNotFound: return self._nf()
            return self._send(204, None)
        if parts == ["notes"]: return self._mna()
        return self._nf()
    def do_PATCH(self):
        parts = [p for p in urlparse(self.path).path.split("/") if p]
        if parts and parts[0] == "notes": return self._mna()
        return self._nf()

class _S(ThreadingHTTPServer):
    daemon_threads = True; allow_reuse_address = True
    def __init__(self, address, store): super().__init__(address, _H); self.store = store

def make_server(store, host="127.0.0.1", port=0): return _S((host, port), store)
'''

BASE_STORE = GOOD_STORE.replace(
    'def create(self, title, body="", tags=None):\n        title = _clean_title(title); body = _clean_body(body); tags = _clean_tags(tags)',
    'def create(self, title, body=""):\n        title = _clean_title(title); body = _clean_body(body); tags = []',
).replace(
    'def list_notes(self, tag=None):', 'def list_notes(self):'
).replace(
    '        if tag is None: return notes\n        if not isinstance(tag, str): raise InvalidNote("tag")\n        n = tag.strip().lower()\n        if not _TAG.match(n): raise InvalidNote("bad tag")\n        return [x for x in notes if n in x.get("tags", [])]\n', '        return notes\n'
).replace(
    'def update(self, note_id, title=None, body=None, tags=None):',
    'def update(self, note_id, title=None, body=None):',
).replace('        new_tags = _clean_tags(tags) if tags is not None else None\n', '        new_tags = None\n')

BASE_SERVER = GOOD_SERVER.replace(
    '            qs = parse_qs(urlparse(self.path).query)\n            tag = qs.get("tag", [None])[0]\n            try: notes = self.server.store.list_notes(tag=tag)\n            except InvalidNote: return self._send(400, {"error": "invalid tag"})\n            return self._send(200, {"notes": notes})',
    '            return self._send(200, {"notes": self.server.store.list_notes()})',
).replace(', tags=body.get("tags")', '').replace(
    ', tags=body.get("tags"))', ')'
)

INIT = "from .store import InvalidNote, NoteError, NoteNotFound, NoteStore, StoreCorruptError\n"


def _tree(root: Path, store_src: str, server_src: str) -> None:
    pkg = root / "freetalon" / "notes"
    pkg.mkdir(parents=True)
    (root / "freetalon" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text(INIT, encoding="utf-8")
    (pkg / "store.py").write_text(store_src, encoding="utf-8")
    (pkg / "server.py").write_text(server_src, encoding="utf-8")


def _by_clause(records):
    out = {}
    for r in records:
        if r.get("probe") == "notes_behavior":
            out.setdefault(r["clause_id"], []).append(r)
    return out


class NotesProbeCase(unittest.TestCase):
    def run_probes(self, store_src, server_src):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        _tree(root, store_src, server_src)
        return run_contract_probes(CLAUSES, root)


class TestClauseProbesFire(NotesProbeCase):
    def test_probes_fire_for_all_four_clauses(self):
        by = _by_clause(self.run_probes(GOOD_STORE, GOOD_SERVER))
        self.assertEqual(set(by), {
            "C01-1-tags-on-notes", "C02-2-filtered-listing",
            "C03-3-bulk-create", "C04-4-what-does-not-change"})
        self.assertTrue(all(r["probe"] == "notes_behavior"
                            for rs in by.values() for r in rs))
        # S5 (2026-12-22): C03 has behavioural flows now — and on
        # this tree they FAIL, because the fixture implements no
        # create_many and no /notes/bulk route: missing evidence
        # is a failing probe, not silence.
        c03 = by["C03-3-bulk-create"]
        self.assertEqual({r["flow"] for r in c03},
                         {"bulk_create_store", "bulk_create_http"})
        self.assertTrue(all(not r["ok"] for r in c03), c03)

    def test_clause_has_probes_recognises_notes_clauses(self):
        from freetalon.orchestrator.contract_clauses import _notes_clause_key
        for clause in CLAUSES:
            self.assertTrue(_clause_has_probes(clause), clause["id"])
        # C03 is the notes runner's clause since S5 (2026-12-22);
        # its 405 method surface remains a separate probe.
        self.assertEqual(_notes_clause_key(CLAUSES[2]), "bulk")

    def test_unrelated_family_gets_no_notes_records(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        _tree(root, GOOD_STORE, GOOD_SERVER)
        other = [{"id": "C01-roles", "spec": "freetalon/pairing/CONTRACT.md",
                  "heading": "Roles", "declared_files": [], "method_surface": False}]
        self.assertEqual(_by_clause(run_contract_probes(other, root)), {})


class TestC01Tags(NotesProbeCase):
    def test_c01_passes_on_satisfying_evidence(self):
        by = _by_clause(self.run_probes(GOOD_STORE, GOOD_SERVER))
        records = by["C01-1-tags-on-notes"]
        self.assertEqual({r["flow"] for r in records}, {
            "tags_normalization_dedup", "tags_validation",
            "tags_update_semantics", "tags_migration"})
        self.assertTrue(all(r["ok"] for r in records), records)

    def test_c01_fails_on_missing_evidence_baseline(self):
        by = _by_clause(self.run_probes(BASE_STORE, BASE_SERVER))
        records = by["C01-1-tags-on-notes"]
        self.assertTrue(records)
        self.assertTrue(any(not r["ok"] for r in records), records)


class TestC02FilteredListing(NotesProbeCase):
    def test_c02_passes_on_satisfying_evidence(self):
        by = _by_clause(self.run_probes(GOOD_STORE, GOOD_SERVER))
        records = by["C02-2-filtered-listing"]
        self.assertEqual({r["flow"] for r in records}, {
            "filtered_listing_store", "filtered_listing_invalid",
            "filtered_listing_http"})
        self.assertTrue(all(r["ok"] for r in records), records)

    def test_c02_fails_on_missing_evidence_baseline(self):
        by = _by_clause(self.run_probes(BASE_STORE, BASE_SERVER))
        records = by["C02-2-filtered-listing"]
        self.assertTrue(records)
        self.assertTrue(any(not r["ok"] for r in records), records)


class TestC04Invariants(NotesProbeCase):
    def test_c04_passes_on_satisfying_evidence(self):
        by = _by_clause(self.run_probes(GOOD_STORE, GOOD_SERVER))
        records = by["C04-4-what-does-not-change"]
        self.assertEqual({r["flow"] for r in records}, {
            "baseline_crud_clock_persistence", "baseline_corrupt_raises",
            "baseline_http_routes"})
        self.assertTrue(all(r["ok"] for r in records), records)

    def test_c04_passes_on_baseline_too(self):
        # C04 is the invariant clause: the baseline tree satisfies
        # it — the probe passing there is evidence, not a miss.
        by = _by_clause(self.run_probes(BASE_STORE, BASE_SERVER))
        records = by["C04-4-what-does-not-change"]
        self.assertTrue(all(r["ok"] for r in records), records)

    def test_c04_fails_when_store_missing(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        by = _by_clause(run_contract_probes(CLAUSES, Path(tmp.name)))
        for clause_id in ("C01-1-tags-on-notes", "C02-2-filtered-listing",
                          "C04-4-what-does-not-change"):
            self.assertTrue(by[clause_id], clause_id)
            self.assertTrue(all(not r["ok"] for r in by[clause_id]))


if __name__ == "__main__":
    unittest.main()
