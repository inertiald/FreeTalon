"""Fill-loop stagnation fingerprinting (2026-11-30).

Extension of repair-stagnation fingerprinting (CPU #3) to the
fill loop. Behind FREETALON_FILL_STAGNATION_ENABLED (default
off -- a separate switch from the repair loop, mirroring the
fill loops own anchor-retry / chunked-emission switches), a
fill fingerprints each failed attempt (normalized delta +
failure signature, the stagnation.py normalization); the same
signature with a materially identical delta at the cap
(default 2) stops that fill early and the attempt is recorded
with outcome "stalled", distinct from an ordinary "rejected".

Covered:
- (a) identical repeated fill delta increments the signature
  count (tracker level and in _fill_node_payload);
- (b) a differing delta does not count toward the same
  signature / does not stall;
- (c) cap reached -> StalledFillError, recorded "stalled";
- (d) flag OFF -> behaviour identical to base: identical
  repeats burn the ordinary fill budget, the final error is
  the ordinary LLMResponseError, no stalled record.
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.lineage import drain_pending_lineage
from freetalon.orchestrator.models import PlanNode
from freetalon.orchestrator.planner import _fill_node_payload
from freetalon.orchestrator.stagnation import (
    FillStagnationTracker,
    StalledFillError,
    fill_stagnation_enabled,
    fill_stagnation_limit,
    repair_fingerprint,
)

ERR = ["your previous payloads \"content\" was number, not a string"]
DELTA_A = json.dumps({"content": 123})
DELTA_A_VARIANT = "{ \"content\" : 123 }"
DELTA_B = json.dumps({"content": 456})


@contextlib.contextmanager
def _flag(value, limit=None):
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FREETALON_FILL_STAGNATION_ENABLED", None)
        os.environ.pop("FREETALON_FILL_STAGNATION_LIMIT", None)
        if value is not None:
            os.environ["FREETALON_FILL_STAGNATION_ENABLED"] = value
        if limit is not None:
            os.environ["FREETALON_FILL_STAGNATION_LIMIT"] = limit
        yield


class FillFlagTests(unittest.TestCase):
    def test_env_parsing(self) -> None:
        with _flag(None):
            self.assertFalse(fill_stagnation_enabled())
            self.assertEqual(fill_stagnation_limit(), 2)
        for truthy in ("1", "true", "TRUE", "yes", "on", " On "):
            with _flag(truthy):
                self.assertTrue(fill_stagnation_enabled(), truthy)
        for falsy in ("0", "false", "off", "", "banana"):
            with _flag(falsy):
                self.assertFalse(fill_stagnation_enabled(), falsy)
        with _flag("1", limit="3"):
            self.assertEqual(fill_stagnation_limit(), 3)
        with _flag("1", limit="banana"):
            self.assertEqual(fill_stagnation_limit(), 2)
        with _flag("1", limit="0"):
            self.assertEqual(fill_stagnation_limit(), 2)


class FillFingerprintTests(unittest.TestCase):
    def test_a_identical_repeated_delta_increments_count(self) -> None:
        fp1 = repair_fingerprint(DELTA_A, (), ERR)
        fp2 = repair_fingerprint(DELTA_A_VARIANT, (), ERR)
        self.assertEqual(fp1.fingerprint, fp2.fingerprint)
        tracker = FillStagnationTracker(limit=2)
        self.assertEqual(tracker.observe(fp1), 1)
        self.assertFalse(tracker.stalled(fp1))
        self.assertEqual(tracker.observe(fp2), 2)
        self.assertTrue(tracker.stalled(fp2))

    def test_b_differing_delta_does_not_count(self) -> None:
        fp1 = repair_fingerprint(DELTA_A, (), ERR)
        fp2 = repair_fingerprint(DELTA_B, (), ERR)
        self.assertNotEqual(fp1.fingerprint, fp2.fingerprint)
        tracker = FillStagnationTracker(limit=2)
        self.assertEqual(tracker.observe(fp1), 1)
        self.assertEqual(tracker.observe(fp2), 1)
        self.assertFalse(tracker.stalled(fp2))

    def test_b_differing_failure_does_not_count(self) -> None:
        fp1 = repair_fingerprint(DELTA_A, (), ERR)
        fp2 = repair_fingerprint(DELTA_A, (), ["some other failure"])
        self.assertNotEqual(fp1.fingerprint, fp2.fingerprint)


def _node(target: Path) -> PlanNode:
    return PlanNode(
        id="node-1",
        objective="Write the module.",
        assigned_claw="scaffold",
        inputs={"file_path": str(target), "content_intent": "create"},
        criteria=[{"type": "file_exists", "path": str(target)}],
    )


class FillLoopIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        # Hygiene: _fill_node_payload emits fill prompts to the
        # lineage pending buffer (initial phase, no sink in a
        # test process); drain it before and after so no other
        # test (test_lineage) sees this file's records.
        drain_pending_lineage(lambda record: None)
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.target = Path(self.root) / "mod.py"
        self.node = _node(self.target)

    def tearDown(self) -> None:
        drain_pending_lineage(lambda record: None)
        self._tmp.cleanup()

    def _run_fill(self, responses):
        prompts: list[str] = []
        records: list[dict] = []

        def fake_call(system, prompt, settings=None):
            prompts.append(prompt)
            return responses[min(len(prompts) - 1, len(responses) - 1)]

        def fake_record(**kwargs):
            records.append(kwargs)

        with patch(
            "freetalon.orchestrator.planner.call_llm",
            side_effect=fake_call,
        ), patch(
            "freetalon.orchestrator.planner._record_planner_attempt",
            side_effect=fake_record,
        ):
            try:
                _fill_node_payload(
                    self.node,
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
                return prompts, records, exc
        raise AssertionError("fill unexpectedly succeeded")

    def test_c_cap_reached_is_stalled_distinct_from_failure(self) -> None:
        with _flag("1"):
            prompts, records, exc = self._run_fill([DELTA_A, DELTA_A_VARIANT])
        # BACKLOG #164 (A-2) supersedes this test's original
        # expectation: at the #157 base the second identical
        # attempt stopped the fill outright (2 prompts). The
        # stall response now escalates per node first -- the
        # first stall (attempt 2, whole_file strategy) forces a
        # strategy change to the edits representation, and the
        # StalledFillError fires only when the SECOND distinct
        # strategy stalls too (attempt 4). The detector's
        # accounting is unchanged: the error is still the
        # distinct "stalled" outcome with stagnation_count 2.
        self.assertEqual(len(prompts), 4)
        self.assertIsInstance(exc, StalledFillError)
        self.assertEqual(exc.outcome, "stalled")
        # Tracker #184 P3 note: the tracker is no longer
        # re-minted on the strategy switch -- this count is now
        # read off the SAME run-scoped tracker instance. It stays
        # 2 because counts are per-fingerprint and the second
        # strategy's stalled fingerprint is a distinct fingerprint
        # reaching the cap on the shared tracker (attempt 4, as
        # before); what P3 removes is the fresh budget, verified
        # by the planner-source test in test_sweep_p3.
        self.assertEqual(exc.stagnation_count, 2)
        self.assertTrue(exc.fingerprint)
        self.assertEqual(
            [r["outcome"] for r in records],
            ["rejected", "stalled", "rejected", "stalled"],
        )
        stalled_notes = records[1].get("fill_notes") or ()
        self.assertTrue(
            any(n.startswith("fill_stagnation:") for n in stalled_notes)
        )
        self.assertTrue(
            any(
                n.startswith("fill_strategy_change: whole_file -> edits")
                for n in stalled_notes
            )
        )
        # The third prompt carries the strategy-change directive
        # and the edits form, not the whole-file form.
        self.assertIn("Fill strategy change (system, BACKLOG #164)", prompts[2])
        self.assertIn("Return EITHER", prompts[2])

    def test_b_differing_deltas_burn_ordinary_budget(self) -> None:
        with _flag("1"):
            prompts, records, exc = self._run_fill(
                [DELTA_A, DELTA_B, json.dumps({"content": 789})]
            )
        self.assertEqual(len(prompts), 3)
        self.assertNotIsInstance(exc, StalledFillError)
        self.assertEqual(
            [r["outcome"] for r in records], ["rejected"] * 3
        )

    def test_d_flag_off_behaves_exactly_as_base(self) -> None:
        with _flag(None):
            prompts, records, exc = self._run_fill([DELTA_A])
        # Identical repeats, flag off: ordinary budget (3
        # attempts), ordinary final error, no stalled record.
        self.assertEqual(len(prompts), 3)
        self.assertNotIsInstance(exc, StalledFillError)
        self.assertIn("failed after 3 attempts", str(exc))
        self.assertEqual(
            [r["outcome"] for r in records], ["rejected"] * 3
        )


if __name__ == "__main__":
    unittest.main()
