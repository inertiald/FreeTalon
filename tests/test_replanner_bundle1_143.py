"""BACKLOG #143 — re-planner Bundle 1 (diagnosis #142, items A/B/D).

A: identity-edit amnesty in the re-plan SKELETON parse — a
condemned set mixing real edits with identity trailers (Task C
ba672f1 run 3 attempt 3: 3 real edits + the __main__ trailer) is
no longer rejected wholesale as no_op_edit; an all-identity set
is a no_change_declaration outcome. Authored plans keep the
build-#17 guard exactly.

B: the re-plan prompt carries the VERBATIM body of each edit
target at or under 12 KB (run 3 att. 2 fabricated 2/2 searches,
run 4 att. 2 fabricated 4/5, against signature-only grounding).

D: scoped-edit validation collects ALL per-edit errors with the
identity check LAST (run 4 att. 2 reported only no_op_edit while
4 of 5 searches were also not_found).
"""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.planner import parse_planner_response
from freetalon.orchestrator.scoped_edits import (
    ScopedEdit,
    ScopedEditError,
    apply_scoped_edits,
    collect_scoped_edit_errors,
)

SERVER = '''import unittest

KNOWN = ("a", "b")


def handle(path):
    if path in KNOWN:
        return 200
    return 404


def stats():
    return {}


def recent():
    return []


if __name__ == "__main__":
    unittest.main()
'''

TRAILER = 'if __name__ == "__main__":\n    unittest.main()'

REAL_EDITS = [
    {"search": "        return 200\n    return 404",
     "replace": "        return 200\n    return 400"},
    {"search": "def stats():\n    return {}",
     "replace": "def stats():\n    return {\"ok\": True}"},
    {"search": "def recent():\n    return []",
     "replace": "def recent():\n    return [1, 2]"},
]


def _payload(edits):
    node = {
        "id": "step_1",
        "objective": "Repair the server",
        "depends_on": [],
        "assigned_claw": "scaffold",
        "inputs": {"file_path": "pkg/server.py", "edits": edits},
        "outputs": ["pkg/server.py"],
        "acceptance": ["The file exists."],
        "criteria": [{"type": "file_exists", "path": "pkg/server.py"}],
    }
    return json.dumps({"nodes": [node], "metadata": {}})


class _RepoCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "pkg").mkdir()
        (self.root / "pkg" / "__init__.py").write_text("")
        (self.root / "pkg" / "server.py").write_text(SERVER)

    def _parse(self, edits, **kw):
        return parse_planner_response(
            _payload(edits),
            goal_text="Extend the pairing server",
            repo_root=self.root,
            **kw,
        )


class TestSkeletonIdentityAmnesty(_RepoCase):
    """Run-3 shape: 3 real edits + 1 identity trailer."""

    def test_mixed_set_parses_on_real_edits(self):
        edits = REAL_EDITS + [{"search": TRAILER, "replace": TRAILER}]
        nodes, metadata = self._parse(
            edits, skeleton=True, replan_skeleton=True, clause_mode="delta"
        )
        content = nodes[0].inputs["content"]
        self.assertIn("return 400", content)
        self.assertIn('"ok": True', content)
        self.assertIn("[1, 2]", content)
        self.assertIn(TRAILER, content)
        declarations = metadata.get("identity_edit_declarations")
        self.assertIsInstance(declarations, list)
        self.assertEqual(len(declarations), 1)
        self.assertEqual(declarations[0]["target"], "pkg/server.py")

    def test_all_identity_set_is_no_change_declaration(self):
        edits = [{"search": TRAILER, "replace": TRAILER}]
        nodes, metadata = self._parse(
            edits, skeleton=True, replan_skeleton=True, clause_mode="delta"
        )
        self.assertEqual(nodes[0].inputs["content"], SERVER)
        self.assertEqual(
            nodes[0].inputs.get("_materialized_from"), "no_change"
        )
        self.assertEqual(
            len(metadata.get("identity_edit_declarations") or []), 1
        )

    def test_authored_mixed_set_still_rejected_no_op(self):
        edits = REAL_EDITS + [{"search": TRAILER, "replace": TRAILER}]
        with self.assertRaises(Exception) as caught:
            self._parse(edits)
        self.assertIn("no_op_edit", str(caught.exception))

    def test_identity_over_absent_text_not_amnestied(self):
        ghost = "def ghost():\n    return 9"
        edits = REAL_EDITS + [{"search": ghost, "replace": ghost}]
        with self.assertRaises(Exception) as caught:
            self._parse(
                edits, skeleton=True, replan_skeleton=True,
                clause_mode="delta",
            )
        self.assertIn("not_found", str(caught.exception))


class TestAllErrorsIdentityLast(_RepoCase):
    """Run-4 shape: fabricated searches masked by no_op_edit."""

    def test_collector_reports_every_error_identity_last(self):
        edits = [
            ScopedEdit(search=TRAILER, replace=TRAILER),
            ScopedEdit(search="def fabricated_a():\n    return 1",
                       replace="def fabricated_a():\n    return 2"),
            ScopedEdit(search="def fabricated_b():\n    return 3",
                       replace="def fabricated_b():\n    return 3"),
        ]
        errors = collect_scoped_edit_errors(SERVER, edits)
        kinds = [e.kind for e in errors]
        self.assertEqual(kinds.count("not_found"), 2)
        self.assertEqual(kinds.count("no_op_edit"), 2)
        self.assertLess(
            max(i for i, k in enumerate(kinds) if k == "not_found"),
            min(i for i, k in enumerate(kinds) if k == "no_op_edit"),
        )

    def test_collector_clean_set_and_empty_set(self):
        self.assertEqual(
            collect_scoped_edit_errors(
                SERVER,
                [ScopedEdit(search="return 404", replace="return 400")],
            ),
            [],
        )
        errors = collect_scoped_edit_errors(SERVER, [])
        self.assertEqual([e.kind for e in errors], ["empty_set"])

    def test_apply_scoped_edits_first_error_unchanged(self):
        with self.assertRaises(ScopedEditError) as caught:
            apply_scoped_edits(
                SERVER, [ScopedEdit(search=TRAILER, replace=TRAILER)]
            )
        self.assertEqual(caught.exception.kind, "no_op_edit")

    def test_replan_rejection_names_fabrications_before_identity(self):
        fabricated_identity = (
            "def _handle_stats(self):\n    return self.made_up_body()"
        )
        edits = [
            {"search": fabricated_identity, "replace": fabricated_identity},
            {"search": "def _handle_request(self):\n    return None",
             "replace": "def _handle_request(self):\n    return 1"},
            {"search": TRAILER, "replace": TRAILER},
        ]
        with self.assertRaises(Exception) as caught:
            self._parse(
                edits, skeleton=True, replan_skeleton=True,
                clause_mode="delta",
            )
        text = str(caught.exception)
        self.assertIn("not_found", text)
        self.assertIn("no_op_edit", text)
        self.assertLess(text.index("not_found"), text.index("no_op_edit"))
        self.assertIn("_handle_stats", text)


class TestVerbatimBodyGrounding(unittest.TestCase):
    def _brief(self):
        return {"suspect_map": {"t": {"file": "pkg/server.py",
                                       "modules": []}}}

    def test_small_target_body_rides_verbatim(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "server.py").write_text(SERVER)
            block = planner_module._replan_target_signature_block(
                self._brief(), root
            )
            self.assertIn("Verbatim current content of pkg/server.py",
                          block)
            self.assertIn("    if path in KNOWN:", block)
            self.assertIn("def handle(...):", block)

    def test_oversized_target_keeps_signatures_only(self):
        body_line = "    return 'unique-body-marker-143'"
        big = "def target_fn():\n" + body_line + "\n"
        filler = "".join(
            f"\ndef filler_{i}():\n    return {i}\n" for i in range(400)
        )
        text = big + filler
        self.assertGreater(len(text), 12 * 1024)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "pkg").mkdir()
            (root / "pkg" / "server.py").write_text(text)
            block = planner_module._replan_target_signature_block(
                self._brief(), root
            )
            self.assertIn("def target_fn(...):", block)
            self.assertNotIn("unique-body-marker-143", block)
            self.assertNotIn("Verbatim current content", block)


if __name__ == "__main__":
    unittest.main()
