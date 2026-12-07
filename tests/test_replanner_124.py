"""BACKLOG #124: re-planner robustness fixes A/C/B/D.

A: generated-test deadlock (shutdown without serve_forever) and
no-timeout urlopen AST probe. C: direct-repair module-contract
coherence + standing poison not hard-rejected at re-plan.
B: timeout-unverified clauses split verify-only; anchored
signatures. D: re-plan skeleton inline payload cap.
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import (
    clause_delta_errors,
    generated_test_safety_gaps,
)
from freetalon.orchestrator.models import PlanNode

BROKEN_TEST = '''
import threading, unittest, urllib.request
from pkg.server import make_server

class TestConstruction(unittest.TestCase):
    def test_make_server(self):
        server = make_server(0)
        server.shutdown()
        server.server_close()

    def test_fetch(self):
        req = urllib.request.Request("http://127.0.0.1/")
        urllib.request.urlopen(req)
'''

GOOD_TEST = '''
import threading, unittest, urllib.request
from pkg.server import make_server

class TestServing(unittest.TestCase):
    def test_serve(self):
        server = make_server(0)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            urllib.request.urlopen("http://127.0.0.1/", timeout=5)
        finally:
            server.shutdown()
            server.server_close()
            thread.join()
'''

CLAUSES = [
    {"id": "C01-alpha", "spec": "pkg/SPEC.md", "heading": "Alpha",
     "text": "## Alpha\n", "declared_files": [], "method_surface": False},
    {"id": "C02-beta", "spec": "pkg/SPEC.md", "heading": "Beta",
     "text": "## Beta\n", "declared_files": [], "method_surface": False},
]


def _node(node_id, clauses_inputs=None, **kw):
    inputs = {}
    if clauses_inputs is not None:
        inputs["clauses"] = clauses_inputs
    inputs.update(kw.pop("inputs", {}))
    return PlanNode(id=node_id, objective=f"Node {node_id}",
                    assigned_claw=kw.pop("claw", "bash"), inputs=inputs,
                    criteria=[{"type": "exit_code", "equals": 0}])


class TestGeneratedTestSafety(unittest.TestCase):
    def test_shutdown_without_serve_and_urlopen_no_timeout_flagged(self):
        problems = generated_test_safety_gaps(BROKEN_TEST)
        self.assertTrue(any("shutdown()" in p for p in problems), problems)
        self.assertTrue(any("urlopen()" in p for p in problems), problems)

    def test_threaded_serve_and_timeout_urlopen_pass(self):
        self.assertEqual(generated_test_safety_gaps(GOOD_TEST), [])

    def test_unparseable_content_has_no_gaps(self):
        self.assertEqual(generated_test_safety_gaps("def broken(:\n"), [])


class TestDirectRepairCoherence(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "__init__.py").write_text("")
        (self.root / "pkg" / "server.py").write_text(
            "def main():\n    pass\n\ndef make_server(port):\n    return None\n")

    def tearDown(self):
        self._tmp.cleanup()

    def test_undeclared_cross_module_import_declined(self):
        poison = "try:\n    from pkg.server import _handle_store_error\nexcept ImportError:\n    _handle_store_error = None\n"
        errors = planner_module._direct_repair_coherence_errors(
            "pkg/store.py", poison, self.root)
        self.assertTrue(any("_handle_store_error" in e for e in errors), errors)

    def test_declared_import_passes(self):
        clean = "from pkg.server import make_server\n"
        self.assertEqual(planner_module._direct_repair_coherence_errors(
            "pkg/store.py", clean, self.root), [])

    def test_external_import_never_judged(self):
        clean = "import os\nfrom typing import Any\n"
        self.assertEqual(planner_module._direct_repair_coherence_errors(
            "pkg/store.py", clean, self.root), [])


class TestStandingPoison(unittest.TestCase):
    def test_replan_not_rejected_for_standing_poison(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "freetalon" / "pkg").mkdir(parents=True)
            (root / "freetalon" / "pkg" / "__init__.py").write_text("")
            server = "def main():\n    pass\n\ndef make_server(port):\n    return None\n"
            (root / "freetalon" / "pkg" / "server.py").write_text(server)
            poison_disk = "from freetalon.pkg.server import _handle_store_error\nX = 1\n"
            (root / "freetalon" / "pkg" / "store.py").write_text(poison_disk)
            contract = [{"module": "freetalon/pkg/server.py",
                         "defines": ["main", "make_server"], "statuses": []}]
            nodes = [
                _node("node-1", claw="scaffold",
                      inputs={"file_path": "freetalon/pkg/server.py", "content": server}),
                _node("node-2", claw="scaffold",
                      inputs={"file_path": "freetalon/pkg/store.py",
                              "content": poison_disk + "Y = 2\n"}),
            ]
            records = planner_module._contract_error_records(nodes, contract, root)
            self.assertFalse(
                any("_handle_store_error" in r.message for r in records), records)
            obligations = planner_module._preexisting_contract_violations(
                nodes, contract, root)
            self.assertTrue(
                any("_handle_store_error" in o for o in obligations), obligations)

    def test_newly_introduced_poison_still_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "freetalon" / "pkg").mkdir(parents=True)
            (root / "freetalon" / "pkg" / "__init__.py").write_text("")
            server = "def main():\n    pass\n\ndef make_server(port):\n    return None\n"
            (root / "freetalon" / "pkg" / "server.py").write_text(server)
            (root / "freetalon" / "pkg" / "store.py").write_text("X = 1\n")
            contract = [{"module": "freetalon/pkg/server.py",
                         "defines": ["main", "make_server"], "statuses": []}]
            nodes = [
                _node("node-1", claw="scaffold",
                      inputs={"file_path": "freetalon/pkg/server.py", "content": server}),
                _node("node-2", claw="scaffold",
                      inputs={"file_path": "freetalon/pkg/store.py",
                              "content": "from freetalon.pkg.server import _handle_store_error\n"}),
            ]
            records = planner_module._contract_error_records(nodes, contract, root)
            self.assertTrue(
                any("_handle_store_error" in r.message for r in records), records)


class TestVerifyOnlySplit(unittest.TestCase):
    def _brief(self, **over):
        brief = {
            "uncovered_clauses": [
                {"id": "C01-alpha", "heading": "Alpha",
                 "reasons": ["verification node has not passed"]},
                {"id": "C02-beta", "heading": "Beta",
                 "reasons": ["no implementation node"]},
            ],
            "timeout_diagnostics": [{"node_id": "node-9"}],
            "contract_probe_failures": [],
        }
        brief.update(over)
        return brief

    def test_timeout_unverified_is_verify_only(self):
        must, verify_only = planner_module._replan_required_clause_split(
            self._brief(), CLAUSES)
        self.assertEqual(verify_only, ["C01-alpha"])
        self.assertEqual(must, ["C02-beta"])

    def test_no_timeout_evidence_means_all_must_implement(self):
        brief = self._brief()
        del brief["timeout_diagnostics"]
        must, verify_only = planner_module._replan_required_clause_split(brief, CLAUSES)
        self.assertEqual(verify_only, [])
        self.assertEqual(must, ["C01-alpha", "C02-beta"])

    def test_probe_failed_clause_is_never_verify_only(self):
        brief = self._brief(contract_probe_failures=[
            {"clause_id": "C01-alpha", "probe": "p", "detail": "x"}])
        must, verify_only = planner_module._replan_required_clause_split(brief, CLAUSES)
        self.assertIn("C01-alpha", must)
        self.assertNotIn("C01-alpha", verify_only)

    def test_delta_rule_accepts_verifies_only_for_verify_only_clause(self):
        nodes = [_node("node-1", {"implements": [], "verifies": ["C01-alpha"]})]
        errors = clause_delta_errors(nodes, CLAUSES, ["C01-alpha"],
                                     verify_only_ids=["C01-alpha"])
        self.assertEqual(errors, [])
        errors2 = clause_delta_errors(nodes, CLAUSES, ["C01-alpha"])
        self.assertTrue(any("not implemented" in e for e in errors2), errors2)


class TestAnchoredSignatures(unittest.TestCase):
    def test_signature_block_names_real_class(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "server.py").write_text(
                "class LogStreamHandler(BaseHTTPRequestHandler):\n"
                "    def do_GET(self):\n        pass\n\n"
                "def make_server(port):\n    return None\n")
            brief = {"suspect_map": {"t": {"file": "pkg/server.py", "modules": []}}}
            block = planner_module._replan_target_signature_block(brief, root)
            self.assertIn("class LogStreamHandler", block)
            self.assertIn("def make_server", block)


class TestReplanPayloadCap(unittest.TestCase):
    def test_oversized_inline_payload_rejected(self):
        payload = {"nodes": [{"id": "node-1", "inputs": {"edits": [{"search": "x" * 3000, "replace": "y"}]}}]}
        err = planner_module._replan_skeleton_payload_error(json.dumps(payload))
        self.assertIsNotNone(err)
        codes = [r.code for r in err.plan_errors]
        self.assertIn("replan_payload_too_large", codes)

    def test_small_payload_and_intent_only_pass(self):
        payload = {"nodes": [{"id": "node-1", "inputs": {"content_intent": "edit"}}]}
        self.assertIsNone(planner_module._replan_skeleton_payload_error(json.dumps(payload)))


if __name__ == "__main__":
    unittest.main()
