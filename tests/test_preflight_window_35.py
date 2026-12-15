"""INTAKE #35: preflight/VRAM accounting wired to the 24576 window.

Named shape under test: an unfit model at 24,576 is refused loudly.

#176 raised the planner window 12288 -> 24576 and its planner
comment claimed a build that cannot fit "is refused loudly by
preflight". The raw preflight source did not back that claim on the
run-start path: preflight_model_fit warmed the model up at
``settings.num_ctx if settings.num_ctx else 4096``, and a
default-configured run carries num_ctx=None, so the gate proved
fit at 4096 (~1.5 GB KV) for a run whose planner calls request
24576 (~9.2 GB KV). Worse, that small-window warm-up loaded the
model, so the planner call's own preflight probe then saw a loaded
model, read resident == total as "fits", and never warmed up at
24576 at all.

The fix wires the preflight to the single-source planner window
(intake.PLANNER_NUM_CTX, aliased as planner._PLANNER_NUM_CTX):
a caller-set num_ctx still wins; otherwise the warm-up -- and the
memoization key -- use the planner window. All Ollama interaction
here is mocked; no model is loaded.
"""

from __future__ import annotations

import unittest
from unittest.mock import patch

from freetalon.orchestrator import intake
from freetalon.orchestrator.intake import (
    LLMPreflightError,
    LLMSettings,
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


class TestPreflightPlannerWindow35(unittest.TestCase):
    def setUp(self) -> None:
        intake._PREFLIGHT_PASSED.clear()

    def tearDown(self) -> None:
        intake._PREFLIGHT_PASSED.clear()

    @staticmethod
    def _settings(**overrides: object) -> LLMSettings:
        kwargs: dict = {
            "backend": "ollama",
            "base_url": "http://localhost:11434",
            "model": "m",
        }
        kwargs.update(overrides)
        return LLMSettings(**kwargs)

    def test_single_source_planner_window(self) -> None:
        from freetalon.orchestrator.planner import _PLANNER_NUM_CTX

        self.assertEqual(intake.PLANNER_NUM_CTX, 24576)
        self.assertEqual(_PLANNER_NUM_CTX, intake.PLANNER_NUM_CTX)

    def test_unfit_model_at_24576_is_refused_loudly(self) -> None:
        # Default run-start shape: num_ctx unset. On disk the model
        # "fits"; loaded at the planner window it spills to CPU.
        # The preflight must warm up at 24576 and refuse, naming the
        # partial offload -- not pass it as it did at 4096.
        settings = self._settings()
        self.assertIsNone(settings.num_ctx)
        tags = _report("fits", model_bytes=100, resident_bytes=None)
        loaded = _report("partial_offload", model_bytes=100, resident_bytes=40)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report",
            side_effect=[tags, loaded],
        ), patch(
            "freetalon.orchestrator.intake._warm_up_model", return_value=True
        ) as warm_mock:
            with self.assertRaises(LLMPreflightError) as ctx:
                preflight_model_fit(settings)
        warm_mock.assert_called_once_with(settings, 24576)
        self.assertIn("partially offloads", str(ctx.exception))

    def test_fit_at_24576_passes_and_warms_at_planner_window(self) -> None:
        settings = self._settings()
        tags = _report("fits", model_bytes=100, resident_bytes=None)
        loaded = _report("fits", model_bytes=100, resident_bytes=100)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report",
            side_effect=[tags, loaded],
        ), patch(
            "freetalon.orchestrator.intake._warm_up_model", return_value=True
        ) as warm_mock:
            self.assertIs(preflight_model_fit(settings), loaded)
        warm_mock.assert_called_once_with(settings, intake.PLANNER_NUM_CTX)

    def test_caller_set_num_ctx_still_wins(self) -> None:
        settings = self._settings(num_ctx=8192)
        tags = _report("fits", model_bytes=100, resident_bytes=None)
        loaded = _report("fits", model_bytes=100, resident_bytes=100)
        with patch(
            "freetalon.orchestrator.intake.model_fit_report",
            side_effect=[tags, loaded],
        ), patch(
            "freetalon.orchestrator.intake._warm_up_model", return_value=True
        ) as warm_mock:
            self.assertIs(preflight_model_fit(settings), loaded)
        warm_mock.assert_called_once_with(settings, 8192)


if __name__ == "__main__":
    unittest.main()
