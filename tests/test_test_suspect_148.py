"""BACKLOG #148: test-suspect frame scan must include socketserver
handler-exception traceback blocks.

At e447e71 the Bundle 3 suspect heuristic asserted, in 3/3 Task C
runs, that the failure traceback's frames lived in the test file
and in none of the modules it exercises -- while the same node-9
stderr carried server.py frames inside socketserver
"Exception occurred during processing of request" blocks (the
handler thread's traceback, printed separately from the unittest
traceback). The false premise steered every re-plan at the tests.

Two seams are pinned here:
- planner._test_suspect_evidence scans handler-exception blocks
  (and the brief's implementation_traceback field): an exercised
  module frame there vetoes the suspect verdict;
- judge.implementation_traceback does not let the handler block's
  leading stdlib frames (socketserver.py / http/server.py) crowd
  the exercised module's frame out of the bounded excerpt.
"""
from __future__ import annotations

import sysconfig
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.judge import implementation_traceback
from freetalon.orchestrator.models import PlanNode

# BACKLOG #150: judge.implementation_traceback classifies library
# frames by the RUNNING interpreter's stdlib root (sysconfig), so
# this fixture must spell its stdlib frame paths from that same
# root. The original fixture hardcoded /usr/lib/python3.12, which
# matched the fleet nodes but not the seeker88 hosted runner's
# layout -- there the socketserver/http frames were not recognised
# as library frames and crowded the module frame out of the
# excerpt (hosted GPU tests 47996076054, 1 failure in 2,705).
_STDLIB_ROOT = (sysconfig.get_path("stdlib") or "").rstrip("/")

TEST_TEXT = '''import unittest

from pkg import server  # noqa: F401


class LogStreamTests(unittest.TestCase):
    def test_window_start_invalid_not_number(self):
        status = self._request("/windows/abc")
        self.assertEqual(status, 400)

    def _request(self, path):
        return 500
'''

SERVER_TEXT = "def make_server():\n    return None\n"

FAILING_ID = "tests.test_logstream.LogStreamTests.test_window_start_invalid_not_number"

UNITTEST_TAIL = (
    'Traceback (most recent call last):\n'
    '  File "tests/test_logstream.py", line 43, in _request\n'
    "    return self._request(path)\n"
    "http.client.RemoteDisconnected: Remote end closed connection "
    "without response\n"
)

HANDLER_BLOCK = (
    "Exception occurred during processing of request from "
    "('127.0.0.1', 33370)\n"
    "Traceback (most recent call last):\n"
    f'  File "{_STDLIB_ROOT}/socketserver.py", line 692, '
    "in process_request_thread\n"
    f'  File "{_STDLIB_ROOT}/socketserver.py", line 362, '
    "in finish_request\n"
    f'  File "{_STDLIB_ROOT}/http/server.py", line 436, in handle\n'
    '  File "pkg/server.py", line 187, in do_GET\n'
    '  File "pkg/server.py", line 153, in _handle_request\n'
    "    start_val = float(windows_start_value)\n"
    "ValueError: could not convert string to float: 'abc'\n"
)

HANDLER_BLOCK_STDLIB_ONLY = (
    "Exception occurred during processing of request from "
    "('127.0.0.1', 33370)\n"
    "Traceback (most recent call last):\n"
    f'  File "{_STDLIB_ROOT}/socketserver.py", line 692, '
    "in process_request_thread\n"
    f'  File "{_STDLIB_ROOT}/http/server.py", line 436, in handle\n'
    "BrokenPipeError: [Errno 32] Broken pipe\n"
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class SuspectTreeCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _write(self.root / "pkg" / "__init__.py", "")
        _write(self.root / "pkg" / "server.py", SERVER_TEXT)
        _write(self.root / "tests" / "test_logstream.py", TEST_TEXT)
        self.test_path = self.root / "tests" / "test_logstream.py"

    def _evidence(self, **node_fields):
        brief = {"failed_nodes": [{"id": "node-9", **node_fields}]}
        return planner_module._test_suspect_evidence(
            brief, self.test_path, "tests/test_logstream.py",
            ["pkg/server.py"],
        )


class TestHandlerBlockScan(SuspectTreeCase):
    def test_handler_block_module_frame_vetoes_suspect(self):
        reason = self._evidence(
            diagnostics=UNITTEST_TAIL + HANDLER_BLOCK
        )
        self.assertIsNone(reason)

    def test_handler_block_in_implementation_traceback_vetoes(self):
        # The #147 brief shape: the unittest tail in diagnostics,
        # the handler block carried as implementation_traceback.
        reason = self._evidence(
            diagnostics=UNITTEST_TAIL,
            implementation_traceback=HANDLER_BLOCK,
        )
        self.assertIsNone(reason)

    def test_stdlib_only_handler_block_keeps_suspect(self):
        reason = self._evidence(
            diagnostics=UNITTEST_TAIL + HANDLER_BLOCK_STDLIB_ONLY
        )
        self.assertIsNotNone(reason)
        self.assertIn("none of the modules it exercises", reason)

    def test_test_only_traceback_still_suspect(self):
        reason = self._evidence(diagnostics=UNITTEST_TAIL)
        self.assertIsNotNone(reason)

    def test_replan_diagnostics_no_suspect_banner(self):
        brief = {
            "failing_tests": [FAILING_ID],
            "produced_files": ["pkg/server.py"],
            "failed_nodes": [
                {
                    "id": "node-9",
                    "diagnostics": UNITTEST_TAIL,
                    "implementation_traceback": HANDLER_BLOCK,
                }
            ],
        }
        block, suspect_map = planner_module._replan_diagnostics(
            brief, self.root, has_spec=False
        )
        self.assertNotIn("test_suspect", suspect_map[FAILING_ID])
        self.assertNotIn("TEST SUSPECT (system)", block)


class TestImplementationTracebackHandlerBlock(unittest.TestCase):
    def test_module_frame_survives_stdlib_crowding(self):
        node = PlanNode(
            id="node-9", objective="run tests", assigned_claw="bash",
            inputs={"stderr": UNITTEST_TAIL + HANDLER_BLOCK},
        )
        text = implementation_traceback(node)
        # BACKLOG #150: assert the module frame's presence and
        # identity (file + function), not its exact line number --
        # the line is a fixture-layout detail, not the behaviour
        # under test (the crowding-out seam above is).
        self.assertRegex(
            text, r'File "pkg/server\.py", line \d+, in _handle_request'
        )
        self.assertIn("ValueError", text)
        self.assertNotIn("socketserver.py", text)


if __name__ == "__main__":
    unittest.main()
