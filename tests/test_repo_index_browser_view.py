"""Hermetic regression tests for excluding browser_view from repo_index.

Pins the Batch 1 / PR #40 fix (Stewbert Response #58):
``freetalon/browser_view/server.py`` serves localhost CDP viewer routes
under ``/api/*`` (port 8766). Before this fix, indexing ``browser_view``
put ``"api"`` into ``RepoIndex.route_names()``, causing
``duplicate_scaffold_error`` to reject non-local ``freetalon/api.py``
scaffolds on fleet nodes (breaking 31 ``tests/test_orchestrator_llm.py``
planner-retry fixtures) and causing ``format_repo_context`` to advertise
``freetalon/browser_view/server.py`` as serving the FreeTalon Hive API.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.repo_index import (
    build_repo_index,
    duplicate_scaffold_error,
    format_repo_context,
)


def _write_synthetic_tree(root: Path) -> None:
    (root / "freetalon" / "browser_view").mkdir(parents=True)
    (root / "freetalon" / "orchestrator" / "calibration").mkdir(parents=True)
    (root / "freetalon" / "api.py").write_text(
        'from http.server import BaseHTTPRequestHandler\n'
        'class HiveAPIServer:\n'
        '    def start(self):\n'
        '        class Handler(BaseHTTPRequestHandler):\n'
        '            def do_GET(self):\n'
        '                if path == "/health":\n'
        '                    return self._send(200, {})\n'
        '                if path == "/status":\n'
        '                    return self._send(200, {})\n',
        encoding="utf-8",
    )
    (root / "freetalon" / "browser_view" / "__init__.py").write_text(
        '"""Browser view package."""\n',
        encoding="utf-8",
    )
    (root / "freetalon" / "browser_view" / "server.py").write_text(
        'from http.server import BaseHTTPRequestHandler\n'
        'class BrowserViewServer:\n'
        '    def start(self):\n'
        '        class Handler(BaseHTTPRequestHandler):\n'
        '            def do_GET(self):\n'
        '                if path == "/api/frame.jpg":\n'
        '                    return\n'
        '                if path == "/api/status":\n'
        '                    return\n'
        '                if path == "/api/stream":\n'
        '                    return\n'
        '                if path == "/api/targets":\n'
        '                    return\n'
        '            def do_POST(self):\n'
        '                if path == "/api/input/key":\n'
        '                    return\n'
        '                if path == "/api/input/mouse":\n'
        '                    return\n'
        '                if path == "/api/navigate":\n'
        '                    return\n'
        '                if path == "/api/takeover":\n'
        '                    return\n',
        encoding="utf-8",
    )
    (root / "freetalon" / "orchestrator" / "calibration" / "registry.py").write_text(
        "def list_items():\n    return []\n",
        encoding="utf-8",
    )


class TestRepoIndexBrowserViewExclusion(unittest.TestCase):
    def test_browser_view_excluded_from_index_and_route_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_tree(root)
            index = build_repo_index(root)

            self.assertNotIn("api", index.route_names())
            self.assertIn("health", index.route_names())
            self.assertIn("status", index.route_names())
            self.assertNotIn("freetalon/browser_view/server.py", index.files)
            self.assertNotIn("freetalon/browser_view/server.py", index.frameworks)
            self.assertNotIn("server", index.modules)
            for route, rel in index.routes.items():
                self.assertFalse(
                    rel.startswith("freetalon/browser_view/"),
                    f"browser_view route leaked into index: {route} -> {rel}",
                )

    def test_nonlocal_api_py_scaffold_not_flagged_as_browser_view_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_tree(root)
            index = build_repo_index(root)

            # Simulates fleet-node test runs where the fixture's absolute path
            # does not exist on disk at /home/seeker/projects/FreeTalon.
            foreign_api_path = str(
                root.parent / "nonexistent-checkout" / "freetalon" / "api.py"
            )
            self.assertIsNone(duplicate_scaffold_error(foreign_api_path, index))

            # Real route-stem duplication against freetalon/api.py still fires.
            health_err = duplicate_scaffold_error("api/health.py", index)
            self.assertIsNotNone(health_err)
            self.assertIn("/health", health_err or "")
            self.assertIn("freetalon/api.py", health_err or "")

    def test_format_repo_context_omits_browser_view_api_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_tree(root)
            index = build_repo_index(root)

            ctx = format_repo_context(index)
            self.assertIn("freetalon/api.py", ctx)
            self.assertNotIn("browser_view", ctx)
            self.assertNotIn("/api/frame.jpg", ctx)

    def test_calibration_exclusion_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_synthetic_tree(root)
            index = build_repo_index(root)

            self.assertNotIn("freetalon/orchestrator/calibration/registry.py", index.files)
            self.assertNotIn("registry", index.modules)


if __name__ == "__main__":
    unittest.main()
