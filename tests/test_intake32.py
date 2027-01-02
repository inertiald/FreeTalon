"""INTAKE #32: default-timeout viability, timeout re-issue cap, fit preflight.

The defect (gpu-blip diagnosis, 2026-12-10): a default-configured
run used a 60s client timeout against a default model that only
partially offloads on a 24GB GPU, so plan-class calls straddled
~60s and callers re-issued each timed-out call 5-7 times -- 359
timed-out calls / ~6 GPU-hours wasted. These tests pin the three
fixes: the 900s factory default, the identical-re-issue cap in the
chat transport, and the run-start model-fit preflight.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
import urllib.error
from unittest.mock import patch

from freetalon.orchestrator import intake
from freetalon.orchestrator.intake import (
    LLMBackendError,
    LLMPreflightError,
    LLMSettings,
    LLMTimeoutError,
    _call_ollama,
    _post_json,
    call_llm,
    intake_request,
    preflight_model_fit,
)


def _report(status: str, **overrides: object) -> dict:
    report = {
        "model": "m",
        "status": status,
        "model_bytes": None,
        "vram_bytes": None,
        "resident_bytes": None,
        "detail": "detail",
    }
    report.update(overrides)
    return report


class DefaultTimeoutTests(unittest.TestCase):
    def test_default_timeout_is_900(self) -> None:
        env = {
            k: v
            for k, v in os.environ.items()
            if k != "FREETALON_LLM_TIMEOUT_SECONDS"
        }
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(LLMSettings.from_env().timeout_seconds, 900.0)

    def test_env_override_still_wins(self) -> None:
        with patch.dict(
            os.environ, {"FREETALON_LLM_TIMEOUT_SECONDS": "42"}, clear=False
        ):
            self.assertEqual(LLMSettings.from_env().timeout_seconds, 42.0)


class PostJsonTimeoutTests(unittest.TestCase):
    def test_urlopen_timeout_becomes_llm_timeout(self) -> None:
        with patch(
            "freetalon.orchestrator.intake.urllib.request.urlopen",
            side_effect=TimeoutError("timed out"),
        ):
            with self.assertRaises(LLMTimeoutError):
                _post_json(
                    "http://localhost:11434/api/chat",
                    {"model": "x"},
                    timeout_seconds=5.0,
                )

    def test_urlerror_timeout_reason_becomes_llm_timeout(self) -> None:
        err = urllib.error.URLError(TimeoutError("timed out"))
        with patch(
            "freetalon.orchestrator.intake.urllib.request.urlopen",
            side_effect=err,
        ):
            with self.assertRaises(LLMTimeoutError):
                _post_json(
                    "http://localhost:11434/api/chat",
                    {"model": "x"},
                    timeout_seconds=5.0,
                )

    def test_urlerror_other_reason_stays_generic_backend_error(self) -> None:
        err = urllib.error.URLError("connection refused")
        with patch(
            "freetalon.orchestrator.intake.urllib.request.urlopen",
            side_effect=err,
        ):
            with self.assertRaises(LLMBackendError) as ctx:
                _post_json(
                    "http://localhost:11434/api/chat",
                    {"model": "x"},
                    timeout_seconds=5.0,
                )
        self.assertNotIsInstance(ctx.exception, LLMTimeoutError)


class TimeoutReissueCapTests(unittest.TestCase):
    def setUp(self) -> None:
        intake._TIMEOUT_REISSUE_COUNTS.clear()

    def tearDown(self) -> None:
        intake._TIMEOUT_REISSUE_COUNTS.clear()

    @staticmethod
    def _settings() -> LLMSettings:
        return LLMSettings(
            backend="ollama", base_url="http://localhost:11434", model="test"
        )

    def test_identical_timeouts_are_capped(self) -> None:
        with patch(
            "freetalon.orchestrator.intake._post_json",
            side_effect=LLMTimeoutError("timed out"),
        ) as post_mock:
            # First timeout and first re-issue: plain timeout errors.
            for _ in range(2):
                with self.assertRaises(LLMTimeoutError) as ctx:
                    _call_ollama(self._settings(), "sys", "user")
                self.assertNotIn("re-issue", str(ctx.exception))
            # Second re-issue times out: the cap error names the pattern.
            with self.assertRaises(LLMTimeoutError) as ctx:
                _call_ollama(self._settings(), "sys", "user")
            self.assertIn("re-issue", str(ctx.exception))
            self.assertEqual(post_mock.call_count, 3)
            # A further identical call fails fast -- no network at all.
            with self.assertRaises(LLMTimeoutError) as ctx:
                _call_ollama(self._settings(), "sys", "user")
            self.assertIn("re-issue", str(ctx.exception))
            self.assertEqual(post_mock.call_count, 3)

    def test_success_clears_the_count(self) -> None:
        outcomes = [LLMTimeoutError("t"), {"message": {"content": "ok"}}]
        with patch(
            "freetalon.orchestrator.intake._post_json", side_effect=outcomes
        ):
            with self.assertRaises(LLMTimeoutError):
                _call_ollama(self._settings(), "sys", "user")
            self.assertEqual(_call_ollama(self._settings(), "sys", "user"), "ok")
        self.assertEqual(intake._TIMEOUT_REISSUE_COUNTS, {})

    def test_a_different_call_is_not_capped(self) -> None:
        with patch(
            "freetalon.orchestrator.intake._post_json",
            side_effect=LLMTimeoutError("timed out"),
        ) as post_mock:
            for prompt in ("a", "b", "c", "d"):
                with self.assertRaises(LLMTimeoutError) as ctx:
                    _call_ollama(self._settings(), "sys", prompt)
                self.assertNotIn("re-issue", str(ctx.exception))
            self.assertEqual(post_mock.call_count, 4)


class PreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        intake._PREFLIGHT_PASSED.clear()

    def tearDown(self) -> None:
        intake._PREFLIGHT_PASSED.clear()

    @staticmethod
    def _settings() -> LLMSettings:
        return LLMSettings(
            backend="ollama", base_url="http://localhost:11434", model="m"
        )

    def test_partial_offload_blocks_with_reason(self) -> None:
        report = _report("partial_offload", model_bytes=100, resident_bytes=40)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report", return_value=report
        ):
            with self.assertRaises(LLMBackendError) as ctx:
                preflight_model_fit(self._settings())
        self.assertIn("partially offloads", str(ctx.exception))

    def test_exceeds_vram_blocks(self) -> None:
        report = _report("exceeds_vram", model_bytes=200, vram_bytes=100)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report", return_value=report
        ):
            with self.assertRaises(LLMBackendError) as ctx:
                preflight_model_fit(self._settings())
        self.assertIn("exceeds this GPU", str(ctx.exception))

    def test_loaded_fits_passes(self) -> None:
        report = _report("fits", model_bytes=100, resident_bytes=100)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report", return_value=report
        ):
            self.assertIs(preflight_model_fit(self._settings()), report)

    def test_unknown_proceeds(self) -> None:
        with patch(
            "freetalon.orchestrator.intake.model_fit_report",
            return_value=_report("unknown"),
        ):
            self.assertIsNotNone(preflight_model_fit(self._settings()))

    def test_probe_exception_proceeds(self) -> None:
        with patch(
            "freetalon.orchestrator.intake.model_fit_report",
            side_effect=RuntimeError("boom"),
        ):
            self.assertIsNone(preflight_model_fit(self._settings()))

    def test_unloaded_fits_warms_up_and_blocks_on_spill(self) -> None:
        tags = _report("fits", model_bytes=100, resident_bytes=None)
        loaded = _report("partial_offload", model_bytes=100, resident_bytes=40)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report",
            side_effect=[tags, loaded],
        ), patch(
            "freetalon.orchestrator.intake._warm_up_model", return_value=True
        ) as warm_mock:
            with self.assertRaises(LLMBackendError):
                preflight_model_fit(self._settings())
        warm_mock.assert_called_once()

    def test_unloaded_fits_warms_up_and_passes_when_resident(self) -> None:
        tags = _report("fits", model_bytes=100, resident_bytes=None)
        loaded = _report("fits", model_bytes=100, resident_bytes=100)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report",
            side_effect=[tags, loaded],
        ), patch(
            "freetalon.orchestrator.intake._warm_up_model", return_value=True
        ):
            self.assertIs(preflight_model_fit(self._settings()), loaded)

    def test_non_ollama_backend_skips(self) -> None:
        settings = LLMSettings(
            backend="openai_compatible",
            base_url="http://localhost:8000/v1",
            model="gpt-4o-mini",
        )
        with patch("freetalon.orchestrator.intake.model_fit_report") as fit_mock:
            self.assertIsNone(preflight_model_fit(settings))
        fit_mock.assert_not_called()

    def test_verdict_is_memoized(self) -> None:
        report = _report("fits", model_bytes=100, resident_bytes=100)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report", return_value=report
        ) as fit_mock:
            preflight_model_fit(self._settings())
            preflight_model_fit(self._settings())
        self.assertEqual(fit_mock.call_count, 1)


class RunEntryPreflightTests(unittest.TestCase):
    def setUp(self) -> None:
        intake._PREFLIGHT_PASSED.clear()

    def tearDown(self) -> None:
        intake._PREFLIGHT_PASSED.clear()

    def test_intake_request_blocked_before_any_llm_call(self) -> None:
        report = _report("partial_offload", model_bytes=100, resident_bytes=40)
        settings = LLMSettings(
            backend="ollama", base_url="http://localhost:11434", model="m"
        )
        with patch(
            "freetalon.orchestrator.intake.model_fit_report", return_value=report
        ), patch("freetalon.orchestrator.intake.call_llm") as call_mock:
            with self.assertRaises(LLMBackendError):
                intake_request("do a thing", settings=settings)
        call_mock.assert_not_called()

    def test_planning_stop_is_recorded_not_raised(self) -> None:
        # Build #26 invariant: a planning failure is a recorded
        # outcome (FAILED plan, planning_failure stamp), never an
        # uncaught exception -- the preflight stop must land there.
        # INTAKE #32 follow-up: the stop now comes through the REAL
        # transport path -- the probe is mocked at model_fit_report,
        # the planner's transport is NOT faked, and no chat bytes
        # may be sent before the stop.
        from freetalon.orchestrator.models import TaskIntent
        from freetalon.orchestrator.planner import plan_task_intent

        intent = TaskIntent(goal="Write a script", project_type="script")
        settings = LLMSettings(
            backend="ollama", base_url="http://localhost:11434", model="test"
        )
        report = _report("partial_offload", model_bytes=100, resident_bytes=40)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "freetalon.orchestrator.intake.model_fit_report",
                return_value=report,
            ),
            patch(
                "freetalon.orchestrator.intake._post_json"
            ) as post_mock,
        ):
            plan = plan_task_intent(intent, settings=settings, repo_root=tmp)
        self.assertEqual(plan.nodes, [])
        failure = plan.metadata["planning_failure"]
        self.assertIn("partially offloads", failure["error"])
        post_mock.assert_not_called()


class PreflightPlacementTests(unittest.TestCase):
    """INTAKE #32 follow-up: the preflight is consulted at the
    intake transport boundary, never at the planner layer -- a call
    served by a substituted transport must not probe live Ollama
    state, and a real call must still stop before any chat bytes."""

    def setUp(self) -> None:
        intake._PREFLIGHT_PASSED.clear()

    def tearDown(self) -> None:
        intake._PREFLIGHT_PASSED.clear()

    def test_substituted_planner_transport_never_probes(self) -> None:
        # The planner's transport is faked (the shape of the whole
        # planner test suite): even with a live report that would
        # block, planning proceeds and the probe is never consulted.
        from freetalon.orchestrator.models import TaskIntent
        from freetalon.orchestrator.planner import plan_task_intent

        intent = TaskIntent(goal="Write a script", project_type="script")
        settings = LLMSettings(
            backend="ollama", base_url="http://localhost:11434", model="test"
        )
        skeleton = json.dumps(
            {
                "nodes": [
                    {
                        "id": "step-1",
                        "objective": "Step step-1",
                        "depends_on": [],
                        "assigned_claw": "bash",
                        "inputs": {"command": "true"},
                        "outputs": [],
                        "acceptance": ["The step's effect holds."],
                        "criteria": [{"type": "exit_code", "equals": 0}],
                        "error": None,
                    }
                ],
                "metadata": {},
            }
        )
        report = _report("partial_offload", model_bytes=100, resident_bytes=40)
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch(
                "freetalon.orchestrator.intake.model_fit_report",
                return_value=report,
            ) as fit_mock,
            patch(
                "freetalon.orchestrator.planner.call_llm",
                return_value=skeleton,
            ),
        ):
            plan = plan_task_intent(intent, settings=settings, repo_root=tmp)
        self.assertTrue(plan.nodes)
        self.assertNotIn("planning_failure", plan.metadata)
        fit_mock.assert_not_called()

    def test_real_transport_blocks_before_any_chat_call(self) -> None:
        # The real dispatch path: a mocked partial_offload report
        # stops call_llm with the reason named, and the chat
        # transport is never reached.
        settings = LLMSettings(
            backend="ollama", base_url="http://localhost:11434", model="m"
        )
        report = _report("partial_offload", model_bytes=100, resident_bytes=40)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report",
            return_value=report,
        ), patch("freetalon.orchestrator.intake._post_json") as post_mock:
            with self.assertRaises(LLMPreflightError) as ctx:
                call_llm("sys", "user", settings=settings)
        self.assertIn("partially offloads", str(ctx.exception))
        self.assertIsInstance(ctx.exception, LLMBackendError)
        post_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
