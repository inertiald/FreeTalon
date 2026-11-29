"""Repair-stagnation fingerprinting (2026-11-29).

Behind FREETALON_REPAIR_STAGNATION_ENABLED (default off), a
repair loop fingerprints each failed attempt (normalized delta
+ failure signature); the same signature with a materially
identical delta at the cap (default 2) stops that repair path
early and the attempt is recorded with outcome "stalled",
distinct from an ordinary "rejected", so screening can count
stagnation separately.

Covered:
- identical-delta repeat detected (incl. whitespace, key-order,
  node-order and volatile id/timestamp variation);
- different-delta (or different-failure) not flagged;
- the cap fires at the configured limit, in the tracker and in
  _call_llm_with_repair with a mocked call_llm;
- "stalled" surfaces in the planner attempt records distinctly,
  and the raised error is StalledRepairError;
- flag off, _call_llm_with_repair behaves exactly as before:
  identical repeats burn the ordinary budget and the final
  error is the ordinary rejection, with no stalled record.
"""

from __future__ import annotations

import contextlib
import json
import os
import unittest
from unittest.mock import patch

from freetalon.orchestrator.intake import LLMResponseError
from freetalon.orchestrator.planner import PlanError, _call_llm_with_repair
from freetalon.orchestrator.stagnation import (
    RepairStagnationTracker,
    StalledRepairError,
    normalize_delta,
    repair_fingerprint,
    repair_stagnation_enabled,
    repair_stagnation_limit,
)

PLAN_A = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": "Write the module.",
                "depends_on": [],
                "assigned_claw": "scaffold",
                "inputs": {"file_path": "x.py", "content": "x = 1\n"},
                "outputs": ["x.py"],
                "acceptance": ["exists"],
                "criteria": [{"type": "file_exists", "path": "x.py"}],
            }
        ]
    }
)
# Same delta, materially: keys reordered, whitespace changed,
# nodes' scalar lists reordered.
PLAN_A_VARIANT = json.dumps(
    {
        "nodes": [
            {
                "criteria": [{"path": "x.py", "type": "file_exists"}],
                "acceptance": ["exists"],
                "outputs": ["x.py"],
                "inputs": {"content": "x   =   1", "file_path": "x.py"},
                "assigned_claw": "scaffold",
                "depends_on": [],
                "objective": "Write the module.",
                "id": "step_1",
            }
        ]
    }
)
PLAN_B = json.dumps(
    {
        "nodes": [
            {
                "id": "step_1",
                "objective": "Write the module.",
                "depends_on": [],
                "assigned_claw": "scaffold",
                "inputs": {"file_path": "x.py", "content": "x = 2\n"},
                "outputs": ["x.py"],
                "acceptance": ["exists"],
                "criteria": [{"type": "file_exists", "path": "x.py"}],
            }
        ]
    }
)

ERR = ["Planner node 'step_1' is missing required field 'criteria'."]
ERR_VOLATILE = [
    "Planner node 'step_1' failed at 2026-11-29T07:00:00Z "
    "attempt 3 id 123e4567-e89b-12d3-a456-426614174000 code 42."
]
ERR_VOLATILE_2 = [
    "Planner node 'step_1' failed at 2026-11-29T09:31:12Z "
    "attempt 7 id 987e6543-e21b-12d3-a456-426614174999 code 99."
]


@contextlib.contextmanager
def _flag(value, limit=None):
    with patch.dict(os.environ, {}, clear=False):
        os.environ.pop("FREETALON_REPAIR_STAGNATION_ENABLED", None)
        os.environ.pop("FREETALON_REPAIR_STAGNATION_LIMIT", None)
        if value is not None:
            os.environ["FREETALON_REPAIR_STAGNATION_ENABLED"] = value
        if limit is not None:
            os.environ["FREETALON_REPAIR_STAGNATION_LIMIT"] = limit
        yield


class FlagTests(unittest.TestCase):
    def test_env_parsing(self) -> None:
        with _flag(None):
            self.assertFalse(repair_stagnation_enabled())
            self.assertEqual(repair_stagnation_limit(), 2)
        for truthy in ("1", "true", "TRUE", "yes", "on", " On "):
            with _flag(truthy):
                self.assertTrue(repair_stagnation_enabled(), truthy)
        for falsy in ("0", "false", "off", "", "banana"):
            with _flag(falsy):
                self.assertFalse(repair_stagnation_enabled(), falsy)
        with _flag("1", limit="3"):
            self.assertEqual(repair_stagnation_limit(), 3)
        with _flag("1", limit="banana"):
            self.assertEqual(repair_stagnation_limit(), 2)
        with _flag("1", limit="0"):
            self.assertEqual(repair_stagnation_limit(), 2)


class FingerprintTests(unittest.TestCase):
    def test_identical_delta_repeat_detected(self) -> None:
        fp1 = repair_fingerprint(PLAN_A, ["missing_field"], ERR)
        fp2 = repair_fingerprint(PLAN_A_VARIANT, ["missing_field"], ERR)
        self.assertEqual(fp1.fingerprint, fp2.fingerprint)
        tracker = RepairStagnationTracker(limit=2)
        self.assertEqual(tracker.observe(fp1), 1)
        self.assertFalse(tracker.stalled(fp1))
        self.assertEqual(tracker.observe(fp2), 2)
        self.assertTrue(tracker.stalled(fp2))

    def test_volatile_failure_text_is_the_same_signature(self) -> None:
        fp1 = repair_fingerprint(PLAN_A, [], ERR_VOLATILE)
        fp2 = repair_fingerprint(PLAN_A, [], ERR_VOLATILE_2)
        self.assertEqual(fp1.fingerprint, fp2.fingerprint)

    def test_different_delta_not_flagged(self) -> None:
        fp1 = repair_fingerprint(PLAN_A, ["missing_field"], ERR)
        fp2 = repair_fingerprint(PLAN_B, ["missing_field"], ERR)
        self.assertNotEqual(fp1.fingerprint, fp2.fingerprint)
        tracker = RepairStagnationTracker(limit=2)
        tracker.observe(fp1)
        self.assertEqual(tracker.observe(fp2), 1)
        self.assertFalse(tracker.stalled(fp2))

    def test_same_delta_different_failure_not_flagged(self) -> None:
        fp1 = repair_fingerprint(PLAN_A, ["missing_field"], ERR)
        fp2 = repair_fingerprint(PLAN_A, ["framework"], ["uses Flask."])
        self.assertNotEqual(fp1.fingerprint, fp2.fingerprint)

    def test_cap_fires_at_configured_limit(self) -> None:
        fp = repair_fingerprint(PLAN_A, ["missing_field"], ERR)
        tracker = RepairStagnationTracker(limit=3)
        self.assertEqual(tracker.observe(fp), 1)
        self.assertFalse(tracker.stalled(fp))
        self.assertEqual(tracker.observe(fp), 2)
        self.assertFalse(tracker.stalled(fp))
        self.assertEqual(tracker.observe(fp), 3)
        self.assertTrue(tracker.stalled(fp))

    def test_normalize_delta_drops_volatile_keys(self) -> None:
        a = normalize_delta(
            {"nodes": [], "run_id": "abc", "timestamp": "2026-11-29"}
        )
        b = normalize_delta({"nodes": []})
        self.assertEqual(a, b)


def _run_repair(responses):
    """_call_llm_with_repair over mocked call_llm/parse.

    parse always rejects with the same structured error, so the
    only variable is the response delta the model returns.
    """
    prompts: list[str] = []
    records: list[dict] = []

    def fake_call(system, prompt, settings=None):
        prompts.append(prompt)
        return responses[min(len(prompts) - 1, len(responses) - 1)]

    def fake_parse(text, **kwargs):
        exc = LLMResponseError(ERR[0])
        exc.plan_errors = [
            PlanError(
                code="missing_field", message=ERR[0], node_id="step_1"
            )
        ]
        raise exc

    def fake_record(**kwargs):
        records.append(kwargs)

    with patch(
        "freetalon.orchestrator.planner.call_llm", side_effect=fake_call
    ), patch(
        "freetalon.orchestrator.planner.parse_planner_response",
        side_effect=fake_parse,
    ), patch(
        "freetalon.orchestrator.planner._record_planner_attempt",
        side_effect=fake_record,
    ):
        try:
            _call_llm_with_repair(
                "system", "user", None, max_repairs=5, goal_text="goal"
            )
        except LLMResponseError as exc:
            return prompts, records, exc
    raise AssertionError("repair call unexpectedly succeeded")


class RepairLoopIntegrationTests(unittest.TestCase):
    def test_identical_repeat_stalls_at_cap(self) -> None:
        with _flag("1"):
            prompts, records, exc = _run_repair([PLAN_A, PLAN_A_VARIANT])
        # Cap 2: the second materially identical attempt stops
        # the loop -- no third call despite max_repairs=5.
        self.assertEqual(len(prompts), 2)
        self.assertIsInstance(exc, StalledRepairError)
        self.assertEqual(exc.outcome, "stalled")
        self.assertEqual(exc.stagnation_count, 2)
        self.assertTrue(exc.fingerprint)
        outcomes = [r["outcome"] for r in records]
        self.assertEqual(outcomes, ["rejected", "stalled"])

    def test_different_deltas_burn_the_ordinary_budget(self) -> None:
        plans = [
            json.dumps(
                {
                    "nodes": [
                        {
                            "id": "step_1",
                            "objective": "Write the module.",
                            "depends_on": [],
                            "assigned_claw": "scaffold",
                            "inputs": {
                                "file_path": "x.py",
                                "content": f"x = {n}\n",
                            },
                            "outputs": ["x.py"],
                            "acceptance": ["exists"],
                            "criteria": [
                                {"type": "file_exists", "path": "x.py"}
                            ],
                        }
                    ]
                }
            )
            for n in range(10)
        ]
        with _flag("1"):
            prompts, records, exc = _run_repair(plans)
        # 1 initial + 5 repairs, all distinct deltas: no stall.
        self.assertEqual(len(prompts), 6)
        self.assertNotIsInstance(exc, StalledRepairError)
        self.assertEqual(
            [r["outcome"] for r in records], ["rejected"] * 6
        )

    def test_flag_off_is_the_ordinary_path(self) -> None:
        with _flag(None):
            prompts, records, exc = _run_repair([PLAN_A])
        # Identical repeats, flag off: today's behaviour stands
        # exactly -- the pre-existing stuck detector (limit 3,
        # code+node+payload) ends the call, no attempt is ever
        # recorded "stalled", and no StalledRepairError is raised.
        self.assertEqual(len(prompts), 3)
        self.assertNotIsInstance(exc, StalledRepairError)
        self.assertIn("Repair loop stuck", str(exc))
        self.assertEqual(
            [r["outcome"] for r in records], ["rejected"] * 3
        )


if __name__ == "__main__":
    unittest.main()
