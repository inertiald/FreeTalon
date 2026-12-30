"""Notes HTTP layer — see CONTRACT.md (freetalon/notes/CONTRACT.md)."""

from __future__ import annotations

import json
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

from .store import InvalidNote, NoteNotFound, NoteStore

_MAX_BODY = 65536


class _Handler(BaseHTTPRequestHandler):
    server_version = "Notes/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003
        status = args[1] if len(args) > 1 else "-"
        print(f"{self.command} {self.path} {status}", flush=True)

    def _send_json(self, status, obj):
        body = json.dumps(obj).encode() if obj is not None else b""
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length > _MAX_BODY:
            self._send_json(413, {"error": "body too large"})
            return False, None
        raw = self.rfile.read(length) if length else b""
        if not raw:
            return True, {}
        try:
            return True, json.loads(raw)
        except ValueError:
            self._send_json(400, {"error": "invalid json"})
            return False, None

    def _not_found(self):
        self._send_json(404, {"error": "not found"})

    def _method_not_allowed(self):
        self._send_json(405, {"error": "method not allowed"})

    def _handle_request(self, method):
        parsed = urlparse(self.path)
        path = parsed.path
        parts = [p for p in path.split("/") if p]

        # Determine the logical path for dispatch
        logical_path = None
        if parts == ["notes"]:
            logical_path = "/notes"
        elif len(parts) == 2 and parts[0] == "notes" and parts[1] == "bulk":
            logical_path = "/notes/bulk"
        elif len(parts) == 2 and parts[0] == "notes":
            logical_path = "/notes/<id>"

        KNOWN_PATHS = ('/notes', '/notes/<id>', '/notes/bulk')
        SERVED = {
            ('GET', '/notes'),
            ('POST', '/notes'),
            ('DELETE', '/notes/<id>'),
            ('GET', '/notes/<id>'),
            ('PUT', '/notes/<id>'),
            ('POST', '/notes/bulk')
        }

        if logical_path not in KNOWN_PATHS:
            return self._send_json(404, {"error": "not found"})

        if (method, logical_path) not in SERVED:
            return self._send_json(405, {"error": "method not allowed"})

        # Route bodies
        if logical_path == "/notes" and method == "GET":
            query = parse_qs(parsed.query)
            tag_val = None
            if "tag" in query:
                tag_val = query["tag"][0] if query["tag"] else None
            try:
                notes = self.server.store.list_notes(tag=tag_val)
            except InvalidNote:
                return self._send_json(400, {"error": "invalid tag"})
            return self._send_json(200, {"notes": notes})

        if logical_path == "/notes" and method == "POST":
            ok, body = self._read_json()
            if not ok:
                return
            if not isinstance(body, dict) or "title" not in body:
                return self._send_json(400, {"error": "invalid note"})
            try:
                note = self.server.store.create(
                    body["title"],
                    body.get("body", ""),
                    tags=body.get("tags")
                )
            except InvalidNote:
                return self._send_json(400, {"error": "invalid note"})
            return self._send_json(201, note)

        if logical_path == "/notes/<id>" and method == "GET":
            note_id = parts[1]
            try:
                note = self.server.store.get(note_id)
            except NoteNotFound:
                return self._not_found()
            return self._send_json(200, note)

        if logical_path == "/notes/<id>" and method == "PUT":
            note_id = parts[1]
            ok, body = self._read_json()
            if not ok:
                return
            if not isinstance(body, dict):
                return self._send_json(400, {"error": "invalid note"})
            try:
                note = self.server.store.update(
                    note_id,
                    title=body.get("title"),
                    body=body.get("body"),
                    tags=body.get("tags")
                )
            except NoteNotFound:
                return self._not_found()
            except InvalidNote:
                return self._send_json(400, {"error": "invalid note"})
            return self._send_json(200, note)

        if logical_path == "/notes/<id>" and method == "DELETE":
            note_id = parts[1]
            try:
                self.server.store.delete(note_id)
            except NoteNotFound:
                return self._not_found()
            return self._send_json(204, None)

        if logical_path == "/notes/bulk" and method == "POST":
            ok, body = self._read_json()
            if not ok:
                return
            if not isinstance(body, dict) or "notes" not in body:
                return self._send_json(400, {"error": "invalid bulk request"})
            items = body["notes"]
            if not isinstance(items, list):
                return self._send_json(400, {"error": "invalid bulk request"})
            try:
                notes = self.server.store.create_many(items)
            except InvalidNote:
                return self._send_json(400, {"error": "invalid bulk request"})
            return self._send_json(201, {"notes": notes})

    def do_GET(self):
        self._handle_request("GET")

    def do_POST(self):
        self._handle_request("POST")

    def do_PUT(self):
        self._handle_request("PUT")

    def do_DELETE(self):
        self._handle_request("DELETE")

    def do_PATCH(self):
        self._handle_request("PATCH")

    def do_HEAD(self):
        self._handle_request("HEAD")

    def do_OPTIONS(self):
        self._handle_request("OPTIONS")


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, store):
        super().__init__(address, _Handler)
        self.store = store


def make_server(store, host="127.0.0.1", port=0):
    return _Server((host, port), store)


def main() -> None:
    store = NoteStore(
        Path(
            os.environ.get(
                "FREETALON_NOTES_STORE_PATH",
                "/home/seeker/freetalon-workspace/notes-store.json",
            )
        )
    )
    host = os.environ.get("FREETALON_NOTES_HOST", "127.0.0.1")
    port = int(os.environ.get("FREETALON_NOTES_PORT", "8082"))
    httpd = make_server(store, host=host, port=port)
    print(f"notes serving on {host}:{httpd.server_address[1]}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()


if __name__ == "__main__":
    main()
