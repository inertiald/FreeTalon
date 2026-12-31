"""H4-A: probe-target pin + seeded-id probes (2026-12-31).

Diagnosis: stewbert/tracking/h4-followup-a-split-signature-
diagnosis-2026-12-31.md. Three defects:
1. Brownfield CHANGE goal templates carried no "providing"
   declaration, so _probe_target's goal-text pin missed and the
   fallback scan resolved the generic make_server name to
   freetalon.installpath.server (first in sorted order).
2. The fallback scan was first-match on a generic name with no
   same-package preference, and a cross-package pairing was
   reported ok:true instead of a named split-signature failure.
3. _compile_probes pinned 200 for a placeholder-id GET
   (/domes/0) against a fresh, empty store, where ids are
   prefixed (ob-%06d) -- unsatisfiable on any correct impl.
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
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.tool_loop import ToolLoopRunner
from freetalon.screening.holdout.goal_templates import (
    CHANGE_GOAL_TEMPLATE,
    CHANGE_GOAL_TEMPLATE_H3,
    render_goal,
)


def _scripted(turns):
    def chat(messages, tools, settings):
        return {"content": "", "tool_calls": []}
    return chat


DOME_SPEC = (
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

DOME_STORE = '''
class DomeNotFound(Exception):
    pass


class DomeStore:
    def __init__(self, path):
        self.path = path
        self._next = 1
        self._records = {}

    def create(self, record):
        rid = "ob-%06d" % self._next
        self._next += 1
        view = {"id": rid, "name": record["name"],
                "size": float(record["size"]), "kind": record["kind"]}
        self._records[rid] = view
        return dict(view)

    def get(self, rid):
        if rid not in self._records:
            raise DomeNotFound(rid)
        return dict(self._records[rid])

    def list_all(self):
        return [dict(self._records[k]) for k in sorted(self._records)]
'''

DOME_SERVER = '''
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from freetalon.observatory.store import DomeNotFound


def make_server(store, host="127.0.0.1", port=0):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def _send(self, status, payload):
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _known(self, path):
            return (path == "/health" or path == "/domes"
                    or path.startswith("/domes/"))

        def _handle(self, method):
            path = self.path.split("?")[0]
            if method == "GET" and path == "/health":
                return self._send(200, {"status": "ok"})
            if method == "GET" and path == "/domes":
                return self._send(200, {"items": store.list_all()})
            if method == "GET" and path.startswith("/domes/"):
                rid = path[len("/domes/"):]
                try:
                    return self._send(200, store.get(rid))
                except DomeNotFound:
                    return self._send(404, {"error": "not found"})
            if method == "POST" and path == "/domes":
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if len(raw) > 1024:
                    return self._send(413, {"error": "too large"})
                try:
                    body = json.loads(raw.decode() or "null")
                except ValueError:
                    return self._send(400, {"error": "invalid record"})
                if not isinstance(body, dict) or "record" not in body:
                    return self._send(400, {"error": "invalid record"})
                record = body["record"]
                if not isinstance(record, dict) or not record.get("name"):
                    return self._send(400, {"error": "invalid record"})
                return self._send(201, store.create(record))
            if self._known(path):
                return self._send(405, {"error": "method not allowed"})
            return self._send(404, {"error": "not found"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_PUT(self):
            self._handle("PUT")

        def do_DELETE(self):
            self._handle("DELETE")

        def do_PATCH(self):
            self._handle("PATCH")

    return ThreadingHTTPServer((host, port), Handler)
'''

INSTALLPATH_SERVER = '''
def make_server(store, host="127.0.0.1", port=0):
    raise RuntimeError("installpath server: wrong construction")
'''


class ChangeGoalPinTests(unittest.TestCase):
    def test_change_templates_carry_providing_declaration(self):
        for tpl in (CHANGE_GOAL_TEMPLATE, CHANGE_GOAL_TEMPLATE_H3):
            self.assertIn(
                "freetalon/{package}/store.py providing {store_class}",
                tpl)
            self.assertIn(
                "freetalon/{package}/server.py providing make_server",
                tpl)

    def test_rendered_change_goal_pins_task_package(self):
        for cohort in (None, "H3"):
            goal = render_goal(
                cohort=cohort, is_change=True, package="observatory",
                worktree="/wt", store_class="ObservatoryStore")
            self.assertIn(
                "freetalon/observatory/store.py providing "
                "ObservatoryStore", goal)
            self.assertIn(
                "freetalon/observatory/server.py providing "
                "make_server", goal)


class ProbeTargetTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "freetalon").mkdir()
        (self.root / "freetalon" / "__init__.py").write_text("")
        (self.root / "SPEC.md").write_text(DOME_SPEC)
        (self.root / "tests").mkdir()
        (self.root / "tests" / "__init__.py").write_text("")

    def tearDown(self):
        self._tmp.cleanup()

    def _pkg(self, name, store_src=None, server_src=None):
        pkg = self.root / "freetalon" / name
        pkg.mkdir(parents=True, exist_ok=True)
        (pkg / "__init__.py").write_text("")
        if store_src is not None:
            (pkg / "store.py").write_text(store_src)
        if server_src is not None:
            (pkg / "server.py").write_text(server_src)
        return pkg

    def _runner(self, goal):
        return ToolLoopRunner(
            self.root, goal,
            settings=LLMSettings(model="stub"),
            chat_fn=_scripted([]),
            trace_path=self.root / "trace.jsonl")

    def test_change_goal_resolves_task_package_not_installpath(self):
        self._pkg("observatory", store_src=DOME_STORE.replace(
            "DomeStore", "ObservatoryStore").replace(
            "DomeNotFound", "DomeNotFound"),
            server_src=DOME_SERVER)
        self._pkg("installpath", server_src=INSTALLPATH_SERVER)
        goal = render_goal(
            is_change=True, package="observatory", worktree=str(self.root),
            store_class="ObservatoryStore")
        # The spec's backticked construction names are the fallback
        # bait: DomeStore does not match ObservatoryStore, so use a
        # goal/spec pair where the fallback would scan make_server.
        runner = self._runner(goal)
        target = runner._probe_target()
        self.assertIsNotNone(target)
        self.assertEqual(target["server_module"],
                         "freetalon.observatory.server")
        self.assertEqual(target["store_module"],
                         "freetalon.observatory.store")

    def test_fallback_prefers_factory_in_store_package(self):
        self._pkg("observatory", store_src=DOME_STORE,
                  server_src=DOME_SERVER)
        self._pkg("installpath", server_src=INSTALLPATH_SERVER)
        runner = self._runner("Build the dome service per SPEC.md")
        target = runner._probe_target()
        self.assertIsNotNone(target)
        self.assertEqual(target["server_module"],
                         "freetalon.observatory.server")
        self.assertEqual(target["store_module"],
                         "freetalon.observatory.store")

    def test_split_signature_is_named_failure_not_ok(self):
        # Store in observatory; the ONLY make_server in the tree
        # lives in installpath (a different package).
        self._pkg("observatory", store_src=DOME_STORE)
        self._pkg("installpath", server_src=INSTALLPATH_SERVER)
        runner = self._runner("Build the dome service per SPEC.md")
        target = runner._probe_target()
        self.assertIsNone(target)
        failure = runner._probe_target_failure
        self.assertIsNotNone(failure)
        self.assertFalse(failure["ok"])
        self.assertEqual(failure["failure"], "split_signature")
        self.assertEqual(failure["server_module"],
                         "freetalon.installpath.server")
        self.assertEqual(failure["store_module"],
                         "freetalon.observatory.store")


class SeededGetOneProbeTests(unittest.TestCase):
    def _plan(self):
        sources = [("CONTRACT.md", DOME_SPEC)]
        return tool_loop._compile_probes(sources, [])

    def test_get_one_probe_is_seeded_not_placeholder_pinned(self):
        plan = self._plan()
        probes = plan["probes"]
        get_one = next(
            p for p in probes
            if p["kind"] == "route_success" and p["method"] == "GET"
            and p["path"] == "/domes/0")
        self.assertTrue(get_one.get("seeded_id"))
        self.assertEqual(get_one["seeded_path"], "/domes/<id>")
        self.assertEqual(get_one["expect_status"], 200)
        self.assertEqual(get_one.get("seeded_fallback_status"), 404)
        post = next(
            p for p in probes
            if p["kind"] == "route_success" and p["method"] == "POST")
        self.assertLess(probes.index(post), probes.index(get_one))

    def test_compiled_battery_passes_on_reference_impl(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "freetalon" / "observatory"
            pkg.mkdir(parents=True)
            (root / "freetalon" / "__init__.py").write_text("")
            (pkg / "__init__.py").write_text("")
            (pkg / "store.py").write_text(DOME_STORE)
            (pkg / "server.py").write_text(DOME_SERVER)
            plan = self._plan()
            config = {
                "worktree": str(root),
                "server_module": "freetalon.observatory.server",
                "factory": "make_server",
                "store_module": "freetalon.observatory.store",
                "store_class": "DomeStore",
                "probes": plan["probes"],
            }
            cfg_path = root / "probe-config.json"
            cfg_path.write_text(json.dumps(config))
            runner_path = root / "probe_runner.py"
            runner_path.write_text(tool_loop._PROBE_RUNNER_SOURCE)
            proc = subprocess.run(
                [sys.executable, str(runner_path), str(cfg_path)],
                capture_output=True, text=True, timeout=120)
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            out = json.loads(proc.stdout.strip().splitlines()[-1])
            self.assertTrue(out["construction"]["ok"],
                            out["construction"])
            failures = [r for r in out["results"]
                        if r["outcome"] != "pass"]
            self.assertEqual(failures, [])


if __name__ == "__main__":
    unittest.main()
