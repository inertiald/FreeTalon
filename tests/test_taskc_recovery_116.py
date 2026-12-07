"""BACKLOG #116: Task C recovery-path fixes (#115 diagnosis §2/§4/§5).

Fixtures are the three preserved broken store-binding variants
from the 57c7643 batch (kwargs.pop KeyError, pre-super getattr,
_store=None), the baseline working pattern, the class-attribute
pattern, and the C1/C3 405 dispatch pair (C1 answered 404 for a
known path with the wrong method; C3 carried explicit 405
branches and passed).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import (
    blanket_405_dispatch_gaps,
    cross_method_dispatch_gaps,
    format_clauses_block,
    handler_construction_gaps,
)
from freetalon.orchestrator.intake import LLMSettings
from freetalon.orchestrator.models import (
    ExecutionPlan,
    PlanNode,
    PlanStatus,
    TaskIntent,
)
from freetalon.orchestrator.prompts import (
    planner_system_prompt,
    replan_system_prompt,
)

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

POP_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LogStreamHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        self._store = kwargs.pop("store")
        super().__init__(*args, **kwargs)

    def _handle_get(self):
        if self.path == "/health":
            self._send(200, len(self._store._records))
        elif self.path == "/stats":
            self._send(200, self._store.stats())
        else:
            self._send(404, {})

    def _handle_post(self):
        if self.path == "/ingest":
            self._send(201, self._store.ingest({}))
        else:
            self._send(404, {})

    def do_GET(self):
        self._handle_get()

    def do_POST(self):
        self._handle_post()

    def do_DELETE(self):
        self._send(405, {})


def make_server(store):
    return ThreadingHTTPServer(("127.0.0.1", 0), LogStreamHandler)
"""

PRE_SUPER_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LogStreamHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        self._store = kwargs.pop("store", None)
        if self._store is None:
            self._store = getattr(self.server, "store", None)
        super().__init__(*args, **kwargs)

    def do_GET(self):
        self._send(200, self._store.stats())


def make_server(store):
    bound = type("BoundLogStreamHandler", (LogStreamHandler,), {"store": store})
    return ThreadingHTTPServer(("127.0.0.1", 0), bound)
"""

NONE_SERVER = """
from http.server import BaseHTTPRequestHandler


class LogStreamHandler(BaseHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        self._store = None
        super().__init__(*args, **kwargs)

    def do_GET(self):
        self._send(200, self._store.stats())
"""

WORKING_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LogStreamHandler(BaseHTTPRequestHandler):
    def _handle_get(self):
        if self.path == "/health":
            self._send(200, {"count": len(self.server.store._records)})
        elif self.path == "/stats":
            self._send(200, self.server.store.stats())
        elif self.path == "/ingest":
            self._send(405, {})
        else:
            self._send(404, {})

    def _handle_post(self):
        if self.path == "/ingest":
            self._send(201, self.server.store.ingest({}))
        elif self.path == "/health":
            self._send(405, {})
        elif self.path == "/stats":
            self._send(405, {})
        else:
            self._send(404, {})

    def do_GET(self):
        self._handle_get()

    def do_POST(self):
        self._handle_post()

    def do_DELETE(self):
        self._send(405, {})


def make_server(store):
    server = ThreadingHTTPServer(("127.0.0.1", 0), LogStreamHandler)
    server.store = store
    return server
"""

CLASS_ATTR_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LogStreamHandler(BaseHTTPRequestHandler):
    store = None

    def do_GET(self):
        self._send(200, self.store.stats())


def make_server(store):
    bound = type("BoundLogStreamHandler", (LogStreamHandler,), {"store": store})
    return ThreadingHTTPServer(("127.0.0.1", 0), bound)
"""

MISMATCH_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LogStreamHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._send(200, self.server.store.stats())


def make_server(store):
    bound = type("BoundLogStreamHandler", (LogStreamHandler,), {"store": store})
    return ThreadingHTTPServer(("127.0.0.1", 0), bound)
"""


SUBCLASS_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._send(200, {"notes": self.server.store.list_notes()})

    def _send(self, code, payload):
        pass


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address, store):
        super().__init__(address, _Handler)
        self.store = store


def make_server(store, host="127.0.0.1", port=0):
    return _Server((host, port), store)
"""

SUBCLASS_MISSING_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._send(200, {"notes": self.server.store.list_notes()})

    def _send(self, code, payload):
        pass


class _Server(ThreadingHTTPServer):
    def __init__(self, address, store):
        super().__init__(address, _Handler)
        self.cache = {}


def make_server(store, host="127.0.0.1", port=0):
    return _Server((host, port), store)
"""

SUBCLASS_UNSUPPLIED_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._send(200, {"notes": self.server.store.list_notes()})

    def _send(self, code, payload):
        pass


class _Server(ThreadingHTTPServer):
    def __init__(self, address, store=None):
        super().__init__(address, _Handler)
        self.store = store


def make_server(host="127.0.0.1", port=0):
    return _Server((host, port))
"""

SUBCLASS_KEYWORD_SERVER = SUBCLASS_SERVER.replace(
    "return _Server((host, port), store)",
    "return _Server(address=(host, port), store=store)",
)

SUBCLASS_SETATTR_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._send(200, {"notes": self.server.store.list_notes()})

    def _send(self, code, payload):
        pass


class _Server(ThreadingHTTPServer):
    def __init__(self, address, store):
        super().__init__(address, _Handler)
        setattr(self, "store", store)


def make_server(store, host="127.0.0.1", port=0):
    return _Server((host, port), store)
"""

SUBCLASS_ANNASSIGN_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        self._send(200, {"notes": self.server.store.list_notes()})

    def _send(self, code, payload):
        pass


class _Server(ThreadingHTTPServer):
    def __init__(self, address, store):
        super().__init__(address, _Handler)
        self.store: object = store


def make_server(store, host="127.0.0.1", port=0):
    return _Server((host, port), store)
"""


class TestHandlerConstructionProbe(unittest.TestCase):
    def test_pop_variant_flagged(self) -> None:
        gaps = dict(handler_construction_gaps(POP_SERVER))
        self.assertIn("LogStreamHandler", gaps)
        self.assertTrue(any("kwargs.pop" in p for p in gaps["LogStreamHandler"]))

    def test_pre_super_variant_flagged(self) -> None:
        gaps = dict(handler_construction_gaps(PRE_SUPER_SERVER))
        problems = gaps["LogStreamHandler"]
        self.assertTrue(any("before" in p and "super()" in p for p in problems))

    def test_none_variant_flagged(self) -> None:
        gaps = dict(handler_construction_gaps(NONE_SERVER))
        self.assertTrue(
            any("None" in p for p in gaps["LogStreamHandler"])
        )

    def test_working_pattern_clean(self) -> None:
        self.assertEqual(handler_construction_gaps(WORKING_SERVER), [])

    def test_class_attribute_pattern_clean(self) -> None:
        self.assertEqual(handler_construction_gaps(CLASS_ATTR_SERVER), [])

    def test_channel_mismatch_flagged(self) -> None:
        gaps = dict(handler_construction_gaps(MISMATCH_SERVER))
        self.assertTrue(
            any("never binds" in p for p in gaps["LogStreamHandler"])
        )

    def test_unparseable_clean(self) -> None:
        self.assertEqual(handler_construction_gaps("def broken(:"), [])

    def test_subclass_constructor_pattern_clean(self) -> None:
        # Exact Task B baseline shape (#125): _Server subclass
        # __init__ binds self.store, make_server returns it.
        self.assertEqual(handler_construction_gaps(SUBCLASS_SERVER), [])

    def test_subclass_missing_assignment_flagged(self) -> None:
        gaps = dict(handler_construction_gaps(SUBCLASS_MISSING_SERVER))
        self.assertIn("_Handler", gaps)
        self.assertTrue(
            any("never binds" in p for p in gaps["_Handler"])
        )

    def test_subclass_unsupplied_param_flagged(self) -> None:
        gaps = dict(handler_construction_gaps(SUBCLASS_UNSUPPLIED_SERVER))
        self.assertIn("_Handler", gaps)
        self.assertTrue(
            any("never binds" in p for p in gaps["_Handler"])
        )

    def test_subclass_keyword_supply_clean(self) -> None:
        self.assertEqual(
            handler_construction_gaps(SUBCLASS_KEYWORD_SERVER), []
        )

    def test_subclass_setattr_clean(self) -> None:
        self.assertEqual(handler_construction_gaps(SUBCLASS_SETATTR_SERVER), [])

    def test_subclass_annassign_clean(self) -> None:
        self.assertEqual(
            handler_construction_gaps(SUBCLASS_ANNASSIGN_SERVER), []
        )


class TestCrossMethodDispatchProbe(unittest.TestCase):
    def test_c1_shape_flagged(self) -> None:
        gaps = cross_method_dispatch_gaps(POP_SERVER)
        by_method = {method: missing for _, method, missing in gaps}
        self.assertIn("/ingest", by_method["_handle_get"])
        self.assertIn("/stats", by_method["_handle_post"])
        self.assertNotIn("do_DELETE", by_method)

    def test_c3_shape_clean(self) -> None:
        self.assertEqual(cross_method_dispatch_gaps(WORKING_SERVER), [])


class TestSteering(unittest.TestCase):
    def test_clause_block_carries_canonical_pattern(self) -> None:
        block = format_clauses_block(
            [{"id": "C01-x", "heading": "Methods", "method_surface": True}]
        )
        self.assertIn("HANDLER CONSTRUCTION", block)
        self.assertIn("self.server.store", block)
        self.assertIn("405", block)

    def test_prompts_carry_urlopen_timeout_and_unittest_form(self) -> None:
        for prompt in (planner_system_prompt(), replan_system_prompt()):
            self.assertIn("urlopen", prompt)
            self.assertIn("timeout=", prompt)
            self.assertIn("-m unittest", prompt)


# ── Repair acceptance: a still-broken __init__ repair declines ──

GOAL = "Build a small fixture package with an HTTP handler module."

BROKEN_HANDLER = '''"""Fixture handler."""

from http.server import BaseHTTPRequestHandler


class Handler(BaseHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        self._store = kwargs.pop("store")
        super().__init__(*args, **kwargs)

    def do_GET(self):
        view = self.server.store.poll("KESTREL-0001")
        self.send_response(200)
        self.end_headers()
'''

HANDLER_TEST_TEXT = '''import unittest

from pkg import handler


class HandlerTests(unittest.TestCase):
    def test_handler_module_loads(self):
        self.assertTrue(hasattr(handler, "Handler"))
'''

FAILING_ID = "tests.test_handler.HandlerTests.test_handler_module_loads"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestLocalRepairConstructionProbe(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.handler_path = self.root / "pkg" / "handler.py"
        self.test_path = self.root / "tests" / "test_handler.py"
        _write(self.root / "pkg" / "__init__.py", "")
        _write(self.handler_path, BROKEN_HANDLER)
        _write(self.test_path, HANDLER_TEST_TEXT)

    def _plan(self) -> ExecutionPlan:
        write_node = PlanNode(
            id="node-1",
            objective="Write handler.py",
            hypothesis="the module computes its values",
            assigned_claw="scaffold",
            inputs={
                "file_path": str(self.handler_path),
                "content": BROKEN_HANDLER,
            },
            outputs=[str(self.handler_path)],
            acceptance=["The module exists."],
            criteria=[{"type": "file_exists", "path": str(self.handler_path)}],
            depends_on=[],
            status=PlanStatus.COMPLETED,
        )
        pop_line = next(
            i + 1
            for i, line in enumerate(BROKEN_HANDLER.splitlines())
            if "kwargs.pop" in line
        )
        diagnostics = (
            "Traceback (most recent call last):\n"
            f'  File "{self.handler_path}", line {pop_line}, in __init__\n'
            "KeyError: 'store'"
        )
        run_node = PlanNode(
            id="node-2",
            objective="Run the tests",
            hypothesis="the tests pass",
            assigned_claw="bash",
            inputs={"command": f"./.venv/bin/python {self.test_path}"},
            outputs=[],
            acceptance=["The tests pass."],
            criteria=[{"type": "exit_code", "expected": 0}],
            depends_on=["node-1"],
            status=PlanStatus.FAILED,
            error="exit_code 1 != 0",
            exit_code=1,
            measurement={
                "verdict": "FAIL",
                "results": [
                    {
                        "criterion": {"type": "exit_code", "expected": 0},
                        "detail": "exit_code 1 != 0",
                        "measured": True,
                        "passed": False,
                    }
                ],
                "exit_code": 1,
            },
        )
        self._diagnostics = diagnostics
        return ExecutionPlan(
            plan_id="plan-116",
            intent=TaskIntent(
                goal=GOAL, constraints={"workspace": str(self.root)}
            ),
            nodes=[write_node, run_node],
            metadata={"repo_root": str(self.root)},
        )

    def _brief(self) -> dict:
        return {
            "goal": {"objective": GOAL},
            "plan_id": "plan-116",
            "plan_version": 1,
            "failing_tests": [FAILING_ID],
            "produced_files": ["pkg/handler.py", "tests/test_handler.py"],
            "failed_nodes": [
                {"id": "node-2", "diagnostics": self._diagnostics}
            ],
            "measurements": [],
            "past_experiments": [],
            "remaining_budget": {"replans": 2},
        }

    def test_still_broken_repair_declines(self) -> None:
        plan = self._plan()
        declines: list[dict] = []
        response = (
            "```python\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def __init__(self, *args, **kwargs):\n"
            '        self._store = kwargs.pop("store", None)\n'
            "        self._bound = True\n"
            "        super().__init__(*args, **kwargs)\n"
            "\n"
            "    def do_GET(self):\n"
            '        view = self.server.store.poll("KESTREL-0001")\n'
            "        self.send_response(200)\n"
            "        self.end_headers()\n"
            "```\n"
        )
        with mock.patch.object(
            planner_module, "call_llm", lambda *a, **k: response
        ):
            result = planner_module.try_local_repair(
                plan, self._brief(), SETTINGS, declines=declines
            )
        self.assertIsNone(result)
        self.assertEqual(
            [d["reason"] for d in declines], ["handler_construction_probe"]
        )

    def test_canonical_repair_accepted(self) -> None:
        plan = self._plan()
        declines: list[dict] = []
        response = (
            "```python\n"
            "class Handler(BaseHTTPRequestHandler):\n"
            "    def __init__(self, *args, **kwargs):\n"
            "        super().__init__(*args, **kwargs)\n"
            "\n"
            "    def do_GET(self):\n"
            '        view = self.server.store.poll("KESTREL-0001")\n'
            "        self.send_response(200)\n"
            "        self.end_headers()\n"
            "```\n"
        )
        with mock.patch.object(
            planner_module, "call_llm", lambda *a, **k: response
        ):
            result = planner_module.try_local_repair(
                plan, self._brief(), SETTINGS, declines=declines
            )
        self.assertIsNotNone(result)
        self.assertEqual(declines, [])


if __name__ == "__main__":
    unittest.main()


# ── BACKLOG #135: blanket-405 extension + probe seam wiring ─────
# Fixtures preserve the 99411ee Task C worktree shapes in miniature:
# runs 2/4 carried _handle_get/_handle_post ending in bare 404 plus
# do_PUT/do_DELETE/do_PATCH answering 405 unconditionally.

RUN2_STYLE_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LogStreamHandler(BaseHTTPRequestHandler):
    def _handle_get(self):
        if self.path == "/health":
            self._send(200, {})
        elif self.path == "/stats":
            self._send(200, {})
        else:
            self._send(404, {})

    def _handle_post(self):
        if self.path == "/ingest":
            self._send(201, {})
        else:
            self._send(404, {})

    def do_GET(self):
        self._handle_get()

    def do_POST(self):
        self._handle_post()

    def do_PUT(self):
        self._send(405, {})

    def do_DELETE(self):
        self._send(405, {})


def make_server(store):
    return ThreadingHTTPServer(("127.0.0.1", 0), LogStreamHandler)
"""

DISCRIMINATING_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LogStreamHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self._send(200, {})
        else:
            self._send(404, {})

    def do_PUT(self):
        if self.path in ("/health",):
            self._send(405, {})
        else:
            self._send(404, {})


def make_server(store):
    return ThreadingHTTPServer(("127.0.0.1", 0), LogStreamHandler)
"""

SERVING_BLANKET_SERVER = """
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class LogStreamHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/health":
            self._send(200, {})
        else:
            self._send(405, {})

    def do_POST(self):
        if self.path == "/ingest":
            self._send(201, {})
        else:
            self._send(404, {})


def make_server(store):
    return ThreadingHTTPServer(("127.0.0.1", 0), LogStreamHandler)
"""


class TestBlanket405DispatchProbe(unittest.TestCase):
    def test_run2_style_cross_gaps_flagged(self) -> None:
        by_method = {m: miss for _, m, miss in cross_method_dispatch_gaps(RUN2_STYLE_SERVER)}
        self.assertIn("/ingest", by_method["_handle_get"])
        self.assertIn("/health", by_method["_handle_post"])

    def test_run2_style_blanket_methods_flagged(self) -> None:
        by_method = {m: known for _, m, known in blanket_405_dispatch_gaps(RUN2_STYLE_SERVER)}
        self.assertEqual(set(by_method), {"do_PUT", "do_DELETE"})
        self.assertIn("/health", by_method["do_PUT"])

    def test_discriminating_responder_clean(self) -> None:
        self.assertEqual(blanket_405_dispatch_gaps(DISCRIMINATING_SERVER), [])

    def test_serving_blanket_flagged_by_cross_probe(self) -> None:
        by_method = {m: miss for _, m, miss in cross_method_dispatch_gaps(SERVING_BLANKET_SERVER)}
        self.assertIn("<unknown routes>", by_method["do_GET"])
        self.assertIn("/ingest", by_method["do_GET"])

    def test_unparseable_clean(self) -> None:
        self.assertEqual(blanket_405_dispatch_gaps("def broken(:"), [])


class TestDispatchProbeSeamWiring135(unittest.TestCase):
    CLAUSES_405 = [{"id": "C08-http", "heading": "HTTP API",
                    "method_surface": True}]

    def _content_node(self, content):
        return PlanNode(id="node-1", objective="write server",
                        assigned_claw="bash",
                        inputs={"file_path": "pkg/server.py", "content": content},
                        criteria=[{"type": "exit_code", "equals": 0}])

    def test_parse_seam_rejects_run2_style(self) -> None:
        records = planner_module._method_surface_records(
            [self._content_node(RUN2_STYLE_SERVER)], self.CLAUSES_405)
        codes = [r.code for r in records]
        self.assertIn("cross_method_dispatch", codes)
        self.assertIn("blanket_405_dispatch", codes)

    def test_parse_seam_clean_server_passes_dispatch_probes(self) -> None:
        records = planner_module._method_surface_records(
            [self._content_node(DISCRIMINATING_SERVER)], self.CLAUSES_405)
        codes = [r.code for r in records]
        self.assertNotIn("cross_method_dispatch", codes)
        self.assertNotIn("blanket_405_dispatch", codes)

    def test_fill_seam_rejects_run2_style(self) -> None:
        errors = planner_module._fill_method_surface_errors(
            RUN2_STYLE_SERVER, "pkg/server.py", [], None, self.CLAUSES_405)
        self.assertTrue(any("cross-method dispatch gap" in e for e in errors), errors)
        self.assertTrue(any("blanket-405 dispatch" in e for e in errors), errors)

    def test_fill_seam_no_method_surface_clause_no_dispatch_errors(self) -> None:
        errors = planner_module._fill_method_surface_errors(
            RUN2_STYLE_SERVER, "pkg/server.py", [], None, [])
        self.assertFalse(any("dispatch" in e for e in errors), errors)
