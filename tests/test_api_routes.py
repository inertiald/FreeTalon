"""Route-table inventory and structural guardrail tests for freetalon/api.py.

Replaces the former 12-def qualified-definition pin lifted in T-001 (option b).
"""

from __future__ import annotations

import ast
import unittest
from pathlib import Path

from freetalon.api import API_ROUTES
from freetalon.orchestrator.repo_index import build_repo_index


EXPECTED_API_ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "/health"),
    ("GET", "/status"),
    ("GET", "/metrics"),
    ("GET", "/tasks"),
    ("GET", "/tasks/{task_id}"),
    ("GET", "/resources"),
    ("GET", "/gates"),
    ("GET", "/gates/{packet_id}"),
    ("POST", "/shutdown"),
    ("POST", "/tasks"),
    ("POST", "/tasks/{task_id}/cancel"),
    ("POST", "/gates/{packet_id}/approve"),
    ("POST", "/gates/{packet_id}/deny"),
)

EXPECTED_INDEXED_ROUTES: tuple[str, ...] = (
    "/gates",
    "/gates/\u2026",
    "/health",
    "/metrics",
    "/resources",
    "/shutdown",
    "/status",
    "/tasks",
    "/tasks/\u2026",
)


class TestApiRouteInventory(unittest.TestCase):
    REPO_ROOT = Path(__file__).resolve().parent.parent
    API_PATH = REPO_ROOT / "freetalon" / "api.py"

    def test_api_routes_inventory_matches_contract(self) -> None:
        self.assertEqual(API_ROUTES, EXPECTED_API_ROUTES)

    def test_no_inline_imports_in_api_handlers(self) -> None:
        tree = ast.parse(self.API_PATH.read_text(encoding="utf-8"))
        inline_imports: list[tuple[str, str]] = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for sub in ast.walk(node):
                    if isinstance(sub, (ast.Import, ast.ImportFrom)):
                        inline_imports.append((node.name, ast.unparse(sub)))
        self.assertEqual(inline_imports, [])

    def test_do_get_and_do_post_delegate_to_named_handlers(self) -> None:
        tree = ast.parse(self.API_PATH.read_text(encoding="utf-8"))
        handler_names = {
            node.name
            for node in ast.walk(tree)
            if isinstance(node, ast.FunctionDef) and node.name.startswith("_handle_")
        }
        expected_handlers = {
            "_handle_health",
            "_handle_status",
            "_handle_metrics",
            "_handle_list_tasks",
            "_handle_get_task",
            "_handle_resources",
            "_handle_list_gates",
            "_handle_get_gate",
            "_handle_shutdown",
            "_handle_submit_task",
            "_handle_cancel_task",
            "_handle_decide_gate",
        }
        self.assertTrue(
            expected_handlers.issubset(handler_names),
            f"Missing handlers: {sorted(expected_handlers - handler_names)}",
        )

    def test_repo_index_extracts_all_api_routes_and_framework(self) -> None:
        index = build_repo_index(str(self.REPO_ROOT))
        api_routes = sorted(
            route for route, rel in index.routes.items() if rel == "freetalon/api.py"
        )
        self.assertEqual(tuple(api_routes), EXPECTED_INDEXED_ROUTES)
        self.assertEqual(
            index.frameworks.get("freetalon/api.py"),
            "stdlib http.server",
        )


if __name__ == "__main__":
    unittest.main()
