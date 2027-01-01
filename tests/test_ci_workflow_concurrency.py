"""Hermetic contract tests for GitHub Actions advisory CI concurrency.

Pins the BOARD.md §6 INTAKE (2026-12-29) fix preventing superseded advisory CI
runs from stacking up and starving seeker7's single GPU measurement lane:
- Both ``tests.yml`` and ``gpu-tests.yml`` must declare top-level
  ``concurrency`` with ``cancel-in-progress: true``.
- ``gpu-tests.yml`` must serialize onto a single seeker7 concurrency group and
  must never trigger on ``pull_request`` or ``pull_request_target`` (self-hosted
  runner security invariant).
"""

from __future__ import annotations

import re
import unittest
from pathlib import Path
from unittest import mock

try:
    import yaml  # type: ignore
except ImportError:  # pragma: no cover - stdlib fallback
    yaml = None

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKFLOWS_DIR = REPO_ROOT / ".github" / "workflows"


def _parse_top_level_concurrency(text: str) -> dict[str, object]:
    """Extract top-level ``concurrency:`` block using PyYAML or stdlib fallback."""
    if yaml is not None:
        doc = yaml.safe_load(text)
        conc = doc.get("concurrency")
        return conc if isinstance(conc, dict) else {}

    lines = text.splitlines()
    in_block = False
    out: dict[str, object] = {}
    for line in lines:
        if not in_block:
            if re.match(r"^concurrency:\s*$", line):
                in_block = True
            continue
        if line and not line[0].isspace() and not line.lstrip().startswith("#"):
            break
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if ":" in stripped:
            k, v = stripped.split(":", 1)
            v = v.strip()
            if v.lower() == "true":
                out[k.strip()] = True
            elif v.lower() == "false":
                out[k.strip()] = False
            else:
                out[k.strip()] = v
    return out


class CiWorkflowConcurrencyTests(unittest.TestCase):
    def test_tests_workflow_cancels_superseded_runs(self) -> None:
        path = WORKFLOWS_DIR / "tests.yml"
        self.assertTrue(path.is_file(), f"Missing workflow: {path}")
        conc = _parse_top_level_concurrency(path.read_text(encoding="utf-8"))
        self.assertTrue(
            conc.get("group"),
            "tests.yml must declare a non-empty concurrency.group",
        )
        self.assertIs(
            conc.get("cancel-in-progress"),
            True,
            "tests.yml must set concurrency.cancel-in-progress: true",
        )

    def test_gpu_tests_workflow_serializes_seeker7_and_cancels_superseded(self) -> None:
        path = WORKFLOWS_DIR / "gpu-tests.yml"
        self.assertTrue(path.is_file(), f"Missing workflow: {path}")
        text = path.read_text(encoding="utf-8")
        conc = _parse_top_level_concurrency(text)
        self.assertEqual(
            conc.get("group"),
            "gpu-tests-seeker7",
            "gpu-tests.yml must serialize all advisory runs into a single seeker7 group",
        )
        self.assertIs(
            conc.get("cancel-in-progress"),
            True,
            "gpu-tests.yml must set concurrency.cancel-in-progress: true",
        )

    def test_gpu_tests_never_triggers_on_pull_request_events(self) -> None:
        path = WORKFLOWS_DIR / "gpu-tests.yml"
        text = path.read_text(encoding="utf-8")
        if yaml is not None:
            doc = yaml.safe_load(text)
            on_block = doc.get("on", doc.get(True, {}))
            self.assertIsInstance(on_block, dict)
            self.assertNotIn("pull_request", on_block)
            self.assertNotIn("pull_request_target", on_block)
        else:
            for line in text.splitlines():
                if line.lstrip().startswith("#"):
                    continue
                self.assertNotRegex(line, r"^\s*pull_request(_target)?\s*:")

    def test_stdlib_fallback_parser_matches_workflows(self) -> None:
        tests_text = (WORKFLOWS_DIR / "tests.yml").read_text(encoding="utf-8")
        gpu_text = (WORKFLOWS_DIR / "gpu-tests.yml").read_text(encoding="utf-8")
        with mock.patch.object(
            __import__(__name__, fromlist=["yaml"]), "yaml", None
        ):
            t_conc = _parse_top_level_concurrency(tests_text)
            g_conc = _parse_top_level_concurrency(gpu_text)
        self.assertIs(t_conc.get("cancel-in-progress"), True)
        self.assertTrue(t_conc.get("group"))
        self.assertEqual(g_conc.get("group"), "gpu-tests-seeker7")
        self.assertIs(g_conc.get("cancel-in-progress"), True)


if __name__ == "__main__":
    unittest.main()
