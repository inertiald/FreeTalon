"""BACKLOG #139: contract-first fill prompt for the 405 dispatch probe.

#137 diagnosis: #135 wired the cross-method dispatch probe into
_fill_method_surface_errors as a hard gate, but the fill prompt
never carried the dispatch contract, so attempt 1 burned
deterministically. These tests pin the fix:

- _fill_dispatch_contract_block renders the dispatch table from
  the method_surface clauses' own text (known paths, per-path
  serving methods), the closed method set from
  contract_clauses._CLOSED_METHODS, and the one canonical
  delegating-helper shape — and renders nothing at all when no
  clause is method_surface-flagged;
- a _fill_node_payload attempt-1 prompt for a method_surface .py
  fill carries the block;
- a fill written in the canonical shape passes the probe seam
  (_fill_method_surface_errors) with zero errors, and a mocked
  attempt-1 fill in that shape is accepted in one attempt;
- the gate stays hard: the #135 run-2 shape is still rejected.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    _dispatch_route_table,
    _fill_dispatch_contract_block,
    _fill_method_surface_errors,
    _fill_node_payload,
)

CLAUSES_405 = [
    {
        "id": "C08-http-api",
        "heading": "HTTP API",
        "method_surface": True,
        "text": (
            "## HTTP API\n"
            "| `POST /ingest` | submit one record |\n"
            "| `GET /health` | liveness |\n"
            "| `GET /stats` | counters |\n"
            "Unknown routes -> 404; a known path with the wrong "
            "method -> 405."
        ),
    }
]

CONFORMANT_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

KNOWN_PATHS = ("/health", "/ingest", "/stats",)
SERVED = {("GET", "/health"), ("POST", "/ingest"), ("GET", "/stats")}


class LogStreamHandler(BaseHTTPRequestHandler):
    def _send(self, code, payload):
        pass

    def _handle_request(self, method):
        if self.path not in KNOWN_PATHS:
            self._send(404, {})
            return
        if (method, self.path) not in SERVED:
            self._send(405, {})
            return
        if method == "GET" and self.path == "/health":
            self._send(200, {})
        elif method == "GET" and self.path == "/stats":
            self._send(200, self.server.store.stats())
        elif method == "POST" and self.path == "/ingest":
            self._send(201, self.server.store.ingest({}))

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


def make_server(store):
    server = ThreadingHTTPServer(("127.0.0.1", 0), LogStreamHandler)
    server.store = store
    return server
"""

RUN2_STYLE_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LogStreamHandler(BaseHTTPRequestHandler):
    def _handle_get(self):
        if self.path == "/health":
            self._send(200, {})
        else:
            self._send(404, {})

    def do_GET(self):
        self._handle_get()

    def do_PUT(self):
        self._send(405, {})


def make_server(store):
    return ThreadingHTTPServer(("127.0.0.1", 0), LogStreamHandler)
"""


class DispatchContractBlockTests(unittest.TestCase):
    def test_empty_without_method_surface_clause(self) -> None:
        self.assertEqual(_fill_dispatch_contract_block(None), "")
        self.assertEqual(_fill_dispatch_contract_block([]), "")
        self.assertEqual(
            _fill_dispatch_contract_block(
                [{"id": "C01", "heading": "x", "method_surface": False}]
            ),
            "",
        )

    def test_route_table_from_clause_text(self) -> None:
        routes, known = _dispatch_route_table(CLAUSES_405)
        self.assertEqual(
            routes,
            {"/health": ["GET"], "/ingest": ["POST"], "/stats": ["GET"]},
        )
        self.assertEqual(known, ["/health", "/ingest", "/stats"])

    def test_block_carries_table_closed_set_and_canonical_shape(self) -> None:
        block = _fill_dispatch_contract_block(CLAUSES_405)
        # Known paths + dispatch table
        self.assertIn("/health, /ingest, /stats", block)
        self.assertIn("/ingest: POST", block)
        self.assertIn("/health: GET", block)
        # Closed method set, all seven, with explicit handlers
        self.assertIn(
            "GET, POST, PUT, DELETE, PATCH, HEAD, OPTIONS", block
        )
        self.assertIn("do_PUT", block)
        self.assertIn("do_OPTIONS", block)
        # Canonical delegating-helper shape + the 405/404 rule
        self.assertIn("_handle_request", block)
        self.assertIn("KNOWN_PATHS = ('/health', '/ingest', '/stats',)", block)
        self.assertIn("('POST', '/ingest')", block)
        self.assertIn("405", block)
        self.assertIn("404", block)

    def test_conformant_fill_passes_probe_seam(self) -> None:
        errors = _fill_method_surface_errors(
            CONFORMANT_SERVER, "pkg/server.py", [], None, CLAUSES_405
        )
        self.assertEqual(errors, [])

    def test_gate_stays_hard_for_run2_shape(self) -> None:
        errors = _fill_method_surface_errors(
            RUN2_STYLE_SERVER, "pkg/server.py", [], None, CLAUSES_405
        )
        self.assertTrue(errors)


class FillPromptAttemptOneTests(unittest.TestCase):
    def _node(self, target: Path) -> PlanNode:
        return PlanNode(
            id="node-3",
            objective="Write the full method-surface handler.",
            assigned_claw="scaffold",
            inputs={
                "file_path": str(target),
                "content_intent": "create",
                "clauses": {"implements": ["C08-http-api"], "verifies": []},
            },
            criteria=[{"type": "file_exists", "path": str(target)}],
        )

    def _run_fill(self, node, responses, *, clauses, root):
        prompts: list[str] = []

        def fake_call(system, prompt, settings=None):
            prompts.append(prompt)
            return responses[len(prompts) - 1]

        with patch.object(planner_module, "call_llm", side_effect=fake_call):
            candidate, used = _fill_node_payload(
                node,
                "create",
                settings=None,
                skeleton_json="[]",
                obligations="",
                spec_section="",
                inventory_section="",
                existing_source=None,
                prior_dicts=[],
                repo_root=root,
                goal_text="goal",
                attempt_phase="content_fill",
                clauses=clauses,
            )
        return candidate, used, prompts

    def test_attempt1_prompt_carries_dispatch_contract(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "server.py"
            candidate, used, prompts = self._run_fill(
                self._node(target),
                [json.dumps({"content": CONFORMANT_SERVER})],
                clauses=CLAUSES_405,
                root=root,
            )
        self.assertEqual(used, 1)
        self.assertEqual(len(prompts), 1)
        self.assertIn("DISPATCH CONTRACT", prompts[0])
        self.assertIn("/ingest: POST", prompts[0])
        self.assertIn("_handle_request", prompts[0])
        content = candidate["inputs"]["content"]
        self.assertIn("_handle_request", content)

    def test_no_block_without_method_surface_clauses(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "server.py"
            _candidate, _used, prompts = self._run_fill(
                self._node(target),
                [json.dumps({"content": CONFORMANT_SERVER})],
                clauses=[],
                root=root,
            )
        self.assertNotIn("DISPATCH CONTRACT", prompts[0])


if __name__ == "__main__":
    unittest.main()
