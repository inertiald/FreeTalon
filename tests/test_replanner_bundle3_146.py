"""BACKLOG #146 (Bundle 3, diagnosis #145): re-planner skeleton
prompt budget gate + transport/prompt persistence, test-suspect
surfacing, and the HEAD-body generated-test safety probe.

Run 1 at 85be77d died when the re-plan SKELETON prompt exhausted
the context window (~12,070/12,288 tokens) and no transport
metadata or skeleton prompt was persisted to prove it. Run 3 died
of wrong-target fixation: a generated test json-parsed an empty
HEAD body — unpassable by any server change — and the test-suspect
+ widen-or-die guidance arrived only in the terminal rejection.

call_llm is mocked throughout: no GPU is touched.
"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from freetalon.orchestrator import intake as intake_module
from freetalon.orchestrator import planner as planner_module
from freetalon.orchestrator.contract_clauses import generated_test_safety_gaps
from freetalon.orchestrator.intake import LLMSettings

SETTINGS = LLMSettings(
    backend="ollama", base_url="http://localhost:11434", model="test"
)

HEAD_TEST_TEXT = '''import http.client
import json
import unittest


class LogStreamTests(unittest.TestCase):
    def _request(self, method, path):
        conn = http.client.HTTPConnection("127.0.0.1", 9, timeout=5)
        conn.request(method, path)
        try:
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        except Exception as exc:
            raise exc

    def test_head_method_not_allowed(self):
        status, _ = self._request("HEAD", "/entries")
        self.assertEqual(status, 405)
'''

GUARDED_HEAD_TEST_TEXT = HEAD_TEST_TEXT.replace(
    "return response.status, json.loads(response.read())",
    "body = response.read()\n            return response.status, (json.loads(body) if body else None)",
)

SERVER_TEXT = "def make_server():\n    return None\n"

FAILING_ID = "tests.test_logstream.LogStreamTests.test_head_method_not_allowed"

TRACEBACK_TEST_ONLY = (
    'Traceback (most recent call last):\n'
    '  File "tests/test_logstream.py", line 12, in _request\n'
    "    return response.status, json.loads(response.read())\n"
    "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)"
)

TRACEBACK_WITH_MODULE = (
    'Traceback (most recent call last):\n'
    '  File "pkg/server.py", line 40, in _send\n'
    "    self.wfile.write(body)\n"
    '  File "tests/test_logstream.py", line 12, in _request\n'
    "    return response.status, json.loads(response.read())\n"
    "json.decoder.JSONDecodeError: Expecting value: line 1 column 1 (char 0)"
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class TestHeadBodyProbe(unittest.TestCase):
    def test_unconditional_head_body_parse_flagged(self):
        gaps = generated_test_safety_gaps(HEAD_TEST_TEXT)
        self.assertTrue(any("HEAD" in gap for gap in gaps), gaps)

    def test_decode_wrapped_head_body_parse_flagged(self):
        text = HEAD_TEST_TEXT.replace(
            "json.loads(response.read())",
            'json.loads(response.read().decode("utf-8"))',
        )
        gaps = generated_test_safety_gaps(text)
        self.assertTrue(any("HEAD" in gap for gap in gaps), gaps)

    def test_guarded_head_body_parse_not_flagged(self):
        gaps = generated_test_safety_gaps(GUARDED_HEAD_TEST_TEXT)
        self.assertFalse(any("HEAD" in gap for gap in gaps), gaps)

    def test_no_head_no_flag(self):
        text = HEAD_TEST_TEXT.replace('"HEAD"', '"GET"').replace(
            "test_head_method_not_allowed", "test_get_entries"
        )
        gaps = generated_test_safety_gaps(text)
        self.assertFalse(any("HEAD" in gap for gap in gaps), gaps)


class HeadTreeCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        _write(self.root / "pkg" / "__init__.py", "")
        _write(self.root / "pkg" / "server.py", SERVER_TEXT)
        _write(self.root / "tests" / "test_logstream.py", HEAD_TEST_TEXT)

    def _brief(self, diagnostics: str):
        return {
            "failing_tests": [FAILING_ID],
            "produced_files": ["pkg/server.py"],
            "failed_nodes": [
                {"id": "node-9", "diagnostics": diagnostics}
            ],
        }


class TestTestSuspectSurfacing(HeadTreeCase):
    def test_probe_evidence_names_test_suspect_and_gate_rule(self):
        block, suspect_map = planner_module._replan_diagnostics(
            self._brief(""), self.root, has_spec=False
        )
        self.assertIn("TEST SUSPECT (system)", block)
        self.assertIn("tests/test_logstream.py is a PRIMARY suspect", block)
        self.assertIn("WIDEN-OR-DIE GATE RULE (system)", block)
        entry = suspect_map[FAILING_ID]
        self.assertTrue(entry["test_suspect"])

    def test_traceback_in_test_only_names_suspect(self):
        block, suspect_map = planner_module._replan_diagnostics(
            self._brief(TRACEBACK_TEST_ONLY), self.root, has_spec=False
        )
        self.assertTrue(suspect_map[FAILING_ID].get("test_suspect"))
        self.assertIn("TEST SUSPECT (system)", block)

    def test_traceback_through_module_no_test_suspect_from_frames(self):
        # The probe still fires on this file (HEAD parse), so use a
        # guarded file: frames through the module then yield none.
        _write(
            self.root / "tests" / "test_logstream.py",
            GUARDED_HEAD_TEST_TEXT + "\nfrom pkg import server  # noqa: F401\n",
        )
        block, suspect_map = planner_module._replan_diagnostics(
            self._brief(TRACEBACK_WITH_MODULE), self.root, has_spec=False
        )
        self.assertNotIn("test_suspect", suspect_map[FAILING_ID])
        self.assertNotIn("TEST SUSPECT (system)", block)


class TestTransportMetadata(unittest.TestCase):
    def test_ollama_response_metadata_recorded(self):
        fake = {
            "message": {"content": "{}"},
            "done_reason": "stop",
            "eval_count": 42,
            "prompt_eval_count": 9001,
        }
        with mock.patch.object(
            intake_module, "_post_json", return_value=fake
        ):
            intake_module._call_ollama(SETTINGS, "sys", "user")
        self.assertEqual(
            intake_module.last_transport_metadata(),
            {"done_reason": "stop", "eval_count": 42, "prompt_eval_count": 9001},
        )

    def test_attempt_record_carries_transport_and_prompt(self):
        records: list[dict] = []
        with planner_module.planner_attempt_sink(records.append):
            planner_module._record_planner_attempt(
                phase="replan_skeleton",
                attempt=1,
                outcome="rejected",
                response_text="{}",
                transport={"prompt_eval_count": 9001},
                prompt_text="the skeleton prompt",
            )
        self.assertEqual(records[0]["transport"]["prompt_eval_count"], 9001)
        self.assertEqual(records[0]["prompt_text"], "the skeleton prompt")


class TestSkeletonBudgetGate(unittest.TestCase):
    def test_estimate_is_conservative(self):
        self.assertGreaterEqual(
            planner_module._estimate_prompt_tokens("a" * 350, ""), 100
        )
        self.assertLessEqual(
            planner_module._SKELETON_PROMPT_TOKEN_BUDGET,
            planner_module._PLANNER_NUM_CTX - 2048,
        )

    def test_signature_block_without_bodies(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(root / "pkg" / "store.py", "def f():\n    return 1\n" * 50)
            brief = {
                "suspect_map": {
                    "t": {"file": "pkg/store.py", "modules": []}
                }
            }
            full = planner_module._replan_target_signature_block(brief, root)
            compact = planner_module._replan_target_signature_block(
                brief, root, include_bodies=False
            )
        self.assertIn("Verbatim current content", full)
        self.assertNotIn("Verbatim current content", compact)
        self.assertIn("Anchored signatures", compact)
        self.assertLess(len(compact), len(full))

    def test_tail_diagnostics_compaction(self):
        brief = {
            "failed_nodes": [
                {"id": "n1", "diagnostics": "x" * 5000}
            ]
        }
        trimmed = planner_module._brief_with_tail_diagnostics(brief)
        diag = trimmed["failed_nodes"][0]["diagnostics"]
        self.assertLess(len(diag), 1000)
        self.assertIn("compacted to the tail", diag)
        # The caller's brief is untouched.
        self.assertEqual(len(brief["failed_nodes"][0]["diagnostics"]), 5000)

    def test_over_budget_replan_prompt_is_compacted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write(
                root / "CONTRACT.md",
                "# Contract\n\n" + ("SPEC BODY LINE\n" * 1900),
            )
            _write(root / "pkg" / "__init__.py", "")
            _write(root / "pkg" / "server.py", SERVER_TEXT)
            _write(root / "tests" / "test_logstream.py", HEAD_TEST_TEXT)
            # Fixture sizing (#176 follow-on): #176 raised
            # _PLANNER_NUM_CTX 12288 -> 24576, so the skeleton
            # budget rose 10240 -> 22528 and this fixture's original
            # estimate (12,208 tokens: the 1,900-line CONTRACT.md
            # spec plus the small tree) no longer trips the gate --
            # compaction never fired and the level >= 1 assertion
            # failed. The spec cannot carry the extra mass: the
            # goal-named-spec grounding cap is 32,768 bytes total
            # (~2,183 SPEC BODY LINEs, estimate ~13.4k tokens).
            # The over-budget mass therefore rides the failed
            # node's diagnostics, the brief component the gate's
            # compaction sheds (spec re-grounding dropped at
            # level 2, diagnostics tailed at level 3): 2,500
            # diagnostic lines put the initial estimate at
            # ~28.6k tokens, over the 22,528 budget, and the
            # compacted prompt lands back under it.
            brief = {
                "goal": {"objective": "Build the service in CONTRACT.md"},
                "failing_tests": [FAILING_ID],
                "produced_files": ["pkg/server.py"],
                "failed_nodes": [
                    {
                        "id": "node-9",
                        "diagnostics": "boom\n"
                        + ("DIAGNOSTIC OUTPUT LINE\n" * 2500),
                    }
                ],
            }
            captured: dict = {}

            def fake_repair(system, user, settings, **kwargs):
                captured["user"] = user
                return [], {}

            with mock.patch.object(
                planner_module, "_call_llm_with_repair", side_effect=fake_repair
            ), mock.patch.object(
                planner_module, "_fill_plan_contents", return_value=None
            ):
                planner_module._replan_from_brief(
                    brief, SETTINGS, repo_root=root
                )
            budget = brief["skeleton_prompt_budget"]
            self.assertGreaterEqual(budget["compaction_level"], 1, budget)
            self.assertLessEqual(
                budget["estimated_tokens"], budget["budget_tokens"], budget
            )
            self.assertNotIn("Verbatim current content", captured["user"])


if __name__ == "__main__":
    unittest.main()
