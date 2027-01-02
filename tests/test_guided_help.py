"""Guided-help paradox tests (backlog #100, Pat 2026-12-05).

The node's own GUIDED HELP menu once offered "Screen is blank" and
"Node will not turn on" -- states in which the menu itself cannot be
seen. These tests pin the fix:

  * the node's own FLOWS keep ONLY symptoms a person at a working
    screen can have (the two paradox titles absent, by title and by
    outcome code, not just by menu number);
  * the two moved flows exist off-node in remote_help, with their
    original steps and outcome codes intact;
  * the pairing server serves them under /fleet/help when the fleet
    channel is configured, and 404s them (like every /fleet path)
    when it is not.

The console is loaded by path, like test_node_console_metrics.py:
it is a standalone script, not a package module.
"""

from __future__ import annotations

import importlib.util
import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

from freetalon.pairing.remote_help import (
    REMOTE_FLOWS,
    remote_flow_payload,
    remote_help_index,
    render_flow_lines,
)
from freetalon.pairing.server import make_server
from freetalon.pairing.store import PairingStore

REPO_ROOT = Path(__file__).resolve().parents[1]
CONSOLE_PATH = REPO_ROOT / "freetalon" / "pairing" / "node_console.py"
TOKEN = "guided-help-test-token"

PARADOX_TITLES = {"Screen is blank", "Node will not turn on"}
PARADOX_CODES = {"SCR-FIXED", "SCR-3", "PWR-FIXED", "PWR-2", "PWR-3"}


def _load_console():
    spec = importlib.util.spec_from_file_location(
        "node_console_guided_help_test", CONSOLE_PATH
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class NodeMenuShapeTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        tmp = Path(self._tmp.name)
        env = {
            "FREETALON_VAR": str(tmp / "var"),
            "FREETALON_ETC": str(tmp / "etc"),
            "FREETALON_APPLY": "0",
        }
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.console = _load_console()

    def test_paradox_options_absent_from_node_menu(self) -> None:
        titles = {flow["title"] for flow in self.console.FLOWS.values()}
        self.assertTrue(PARADOX_TITLES.isdisjoint(titles), titles)
        codes = {
            code
            for flow in self.console.FLOWS.values()
            for code, _text in flow["outcomes"].values()
        }
        self.assertTrue(PARADOX_CODES.isdisjoint(codes), codes)

    def test_reachable_symptoms_present(self) -> None:
        titles = {flow["title"] for flow in self.console.FLOWS.values()}
        self.assertIn("No network light", titles)
        self.assertIn("Node is hot or loud", titles)
        # Every remaining flow is a well-formed state machine whose
        # branches land on a step or an outcome.
        for flow in self.console.FLOWS.values():
            self.assertIn(flow["start"], flow["steps"])
            for step in flow["steps"].values():
                for branch in (step["yes"], step["no"]):
                    self.assertTrue(
                        branch in flow["steps"] or branch in flow["outcomes"],
                        branch,
                    )


class RemoteHelpTests(unittest.TestCase):
    def test_moved_flows_present_with_original_codes(self) -> None:
        self.assertEqual(set(REMOTE_FLOWS), {"screen-blank", "wont-turn-on"})
        titles = {flow["title"] for flow in REMOTE_FLOWS.values()}
        self.assertEqual(titles, PARADOX_TITLES)
        codes = {
            code
            for flow in REMOTE_FLOWS.values()
            for code, _text in flow["outcomes"].values()
        }
        self.assertEqual(codes, PARADOX_CODES)

    def test_remote_flows_well_formed(self) -> None:
        for flow in REMOTE_FLOWS.values():
            self.assertIn(flow["start"], flow["steps"])
            for step in flow["steps"].values():
                for branch in (step["yes"], step["no"]):
                    self.assertTrue(
                        branch in flow["steps"] or branch in flow["outcomes"],
                        branch,
                    )

    def test_index_and_payload(self) -> None:
        index = remote_help_index()
        slugs = {entry["slug"] for entry in index["flows"]}
        self.assertEqual(slugs, {"screen-blank", "wont-turn-on"})
        payload = remote_flow_payload("screen-blank")
        self.assertEqual(payload["title"], "Screen is blank")
        self.assertEqual(
            payload["outcomes"]["bad_screen"]["code"], "SCR-3"
        )
        self.assertIsNone(remote_flow_payload("no-such-flow"))

    def test_render_flow_lines(self) -> None:
        lines = render_flow_lines("wont-turn-on")
        text = "\n".join(lines)
        self.assertIn("NODE WILL NOT TURN ON", text)
        self.assertIn("PWR-3", text)
        self.assertIsNone(render_flow_lines("no-such-flow"))


class FleetHelpRouteTests(unittest.TestCase):
    def _serve(self, fleet_dir):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        store = PairingStore(root / "pairing.json", ttl_seconds=600)
        httpd = make_server(
            store,
            TOKEN,
            host="127.0.0.1",
            port=0,
            fleet_dir=str(fleet_dir) if fleet_dir else None,
        )
        thread = threading.Thread(
            target=httpd.serve_forever,
            kwargs={"poll_interval": 0.01},
            daemon=True,
        )
        thread.start()

        def _join_thread() -> None:
            thread.join(timeout=3.0)
            self.assertFalse(
                thread.is_alive(),
                "HTTP server thread did not stop cleanly",
            )

        self.addCleanup(httpd.server_close)
        self.addCleanup(_join_thread)
        self.addCleanup(httpd.shutdown)
        return "http://127.0.0.1:%d" % httpd.server_address[1]

    def _get(self, base, path):
        try:
            with urllib.request.urlopen(base + path, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                return exc.code, json.loads(exc.read().decode("utf-8"))
            finally:
                exc.close()

    def test_help_served_when_fleet_channel_on(self) -> None:
        with tempfile.TemporaryDirectory() as fleet:
            base = self._serve(Path(fleet))
            status, body = self._get(base, "/fleet/help")
            self.assertEqual(status, 200)
            self.assertEqual(
                {entry["slug"] for entry in body["flows"]},
                {"screen-blank", "wont-turn-on"},
            )
            status, body = self._get(base, "/fleet/help/wont-turn-on")
            self.assertEqual(status, 200)
            self.assertEqual(body["title"], "Node will not turn on")
            status, _ = self._get(base, "/fleet/help/no-such-flow")
            self.assertEqual(status, 404)
            # Wrong method on a known help path is a 405, like the
            # rest of the fleet channel.
            req = urllib.request.Request(
                base + "/fleet/help", data=b"{}", method="POST"
            )
            try:
                urllib.request.urlopen(req, timeout=5)
                self.fail("POST /fleet/help should be refused")
            except urllib.error.HTTPError as exc:
                try:
                    self.assertEqual(exc.code, 405)
                finally:
                    exc.close()

    def test_help_404_when_fleet_channel_off(self) -> None:
        base = self._serve(None)
        status, _ = self._get(base, "/fleet/help")
        self.assertEqual(status, 404)
        status, _ = self._get(base, "/fleet/help/screen-blank")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()
