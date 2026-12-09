"""BACKLOG #157: chunked-emission fill-retry defect memory.

Diagnosis (taskc-65e6feb thread 2): run 3 at 65e6feb died before
execution because a node-7 test-file fill was rejected 3/3 by
generated_test_safety_gaps, oscillating between defects
(urlopen-without-timeout -> HEAD-body json gap -> urlopen again).
The fill retry prompt carried ONLY the last attempt's errors
(attempt 3's prompt named attempt 2's defect twice,
undeduplicated), so whole-file regeneration traded gaps and never
held both fixes at once.

Built here:
(1) cumulative, deduplicated defect memory in _fill_node_payload:
    every retry prompt carries ALL defects seen so far in the
    fill, deduplicated, not just the last attempt's;
(2) the generated-test safety probe's known pass patterns stated
    up front in the standing fill prompt for test files, so a
    first attempt can avoid the common gaps.

Replayed in run 3's shape with a mocked call_llm: attempt 1 trips
only the urlopen gap, attempt 2 fixes it but trips only the HEAD
gap, and attempt 3's prompt must name BOTH gaps, each exactly
once; a fill carrying both fixes is accepted by attempt 2.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import (
    _fill_node_payload,
    _fill_test_safety_block,
)

TARGET = "tests/test_logstream_server.py"

# Attempt 1 (run 3's shape): urlopen without timeout=, twice --
# the probe reports the identical gap sentence per call site, so
# the raw error list carries it duplicated. No HEAD anywhere, so
# the HEAD-body gap cannot trip.
ATTEMPT_URL_ONLY = '''import json
import urllib.request


def fetch_json(url):
    with urllib.request.urlopen(url) as resp:
        return json.loads(resp.read())


def fetch_text(url):
    with urllib.request.urlopen(url) as resp:
        return resp.read().decode("utf-8")


class ServerShapeTests:
    def test_fetch(self):
        assert fetch_text("http://127.0.0.1/") == ""
'''

# Attempt 2: urlopen fixed (timeout=), but the helper now issues
# HEAD requests and still json-parses the read body
# unconditionally -- only the HEAD-body gap trips.
ATTEMPT_HEAD_ONLY = '''import json
import urllib.request


def fetch_json(url, method="GET"):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        body = resp.read()
    return json.loads(body)


class ServerShapeTests:
    def test_head(self):
        assert fetch_json("http://127.0.0.1/", method="HEAD") is None
'''

# Both fixes held at once: explicit timeout= AND the parse
# guarded on the body being non-empty.
ATTEMPT_BOTH_FIXED = '''import json
import urllib.request


def fetch_json(url, method="GET"):
    req = urllib.request.Request(url, method=method)
    with urllib.request.urlopen(req, timeout=5) as resp:
        body = resp.read()
    if body:
        return json.loads(body)
    return None


class ServerShapeTests:
    def test_head(self):
        assert fetch_json("http://127.0.0.1/", method="HEAD") is None

    def test_get(self):
        assert fetch_json("http://127.0.0.1/") is None
'''

URLOPEN_GAP = "urlopen() is called without timeout="
HEAD_GAP = "json-parses a response body unconditionally"


def _node() -> PlanNode:
    return PlanNode(
        id="node-7",
        objective="Create the logstream server tests.",
        assigned_claw="scaffold",
        inputs={"file_path": TARGET, "content_intent": "create"},
        criteria=[{"type": "file_exists", "path": TARGET}],
    )


class FillDefectMemory157Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        (Path(self.root) / "tests").mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _run_fill(self, contents):
        prompts: list[str] = []

        def fake_call(system, prompt, settings=None):
            prompts.append(prompt)
            return json.dumps({"content": contents[len(prompts) - 1]})

        with patch(
            "freetalon.orchestrator.planner.call_llm",
            side_effect=fake_call,
        ), patch(
            "freetalon.orchestrator.planner._record_planner_attempt",
            side_effect=lambda **kwargs: None,
        ):
            try:
                candidate, used = _fill_node_payload(
                    _node(),
                    "create",
                    settings=None,
                    skeleton_json="[]",
                    obligations="",
                    spec_section="",
                    inventory_section="",
                    existing_source=None,
                    prior_dicts=[],
                    repo_root=self.root,
                    goal_text="goal",
                    attempt_phase="content_fill",
                )
            except LLMResponseError as exc:
                return None, None, prompts, str(exc)
        return candidate, used, prompts, None

    def test_first_prompt_carries_probe_pass_patterns(self) -> None:
        candidate, used, prompts, error = self._run_fill(
            [ATTEMPT_BOTH_FIXED]
        )
        self.assertIsNone(error)
        self.assertEqual(used, 1)
        self.assertIn("GENERATED-TEST SAFETY", prompts[0])
        self.assertIn("timeout=", prompts[0])
        self.assertIn("HEAD", prompts[0])
        self.assertIn("server_close()", prompts[0])

    def test_both_fixes_accepted_by_attempt_2(self) -> None:
        candidate, used, prompts, error = self._run_fill(
            [ATTEMPT_URL_ONLY, ATTEMPT_BOTH_FIXED]
        )
        self.assertIsNone(error)
        self.assertEqual(used, 2)
        self.assertIsNotNone(candidate)

    def test_oscillation_replay_attempt3_prompt_holds_both(self) -> None:
        candidate, used, prompts, error = self._run_fill(
            [ATTEMPT_URL_ONLY, ATTEMPT_HEAD_ONLY, ATTEMPT_BOTH_FIXED]
        )
        self.assertIsNone(error)
        self.assertEqual(used, 3)
        self.assertEqual(len(prompts), 3)
        # Attempt 2's prompt: only the urlopen gap seen so far,
        # and deduplicated -- attempt 1 tripped it at two call
        # sites, so the raw list carried it twice.
        self.assertEqual(prompts[1].count(URLOPEN_GAP), 1)
        self.assertNotIn(HEAD_GAP, prompts[1])
        # Attempt 3's prompt (run 3's death shape): BOTH defects
        # named, each exactly once -- the urlopen fix from
        # attempt 1 is still in memory after attempt 2 traded it.
        self.assertEqual(prompts[2].count(URLOPEN_GAP), 1)
        self.assertEqual(prompts[2].count(HEAD_GAP), 1)


class TestSafetyBlock157Tests(unittest.TestCase):
    def test_block_only_for_test_targets(self) -> None:
        self.assertEqual(_fill_test_safety_block("src/store.py"), "")
        self.assertIn(
            "GENERATED-TEST SAFETY",
            _fill_test_safety_block("tests/test_logstream_server.py"),
        )
        self.assertIn(
            "GENERATED-TEST SAFETY",
            _fill_test_safety_block("test_store.py"),
        )


if __name__ == "__main__":
    unittest.main()
