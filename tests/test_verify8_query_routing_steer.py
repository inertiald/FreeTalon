"""Verification #8 residual families B + C: query-routing and
health-count steering.

Verification #8's residual diagnostic (2026-12-11) accounted for
all 94 lost checks exactly. Setting the 3 exact-eq collapses
aside, ONE generated-code defect drove almost the entire gap:
routing on the raw request path (``path = self.path``, query
string included) instead of ``urlparse(self.path).path`` -- 19 of
36 runs, 44 lost checks, with /records/recent and /stats failing
as a pair while query-less /health passed. A second family
(2 runs, plus health errors in 2 more) read the /health count as
``len(store.records)`` although the generated store exposes only
the private ``_records`` -- AttributeError in the /health handler.

The fix is generation-side steering in the B3 / build-#25 /
exact-eq style: when a contract declares a query parameter for a
route, the clauses blocks (initial plan and re-plan) state the
parsed-path routing rule up front and require a generated test
that exercises a query-carrying request per query-bearing route;
when a contract pins a /health route returning a count alongside
a public stats() aggregate, the blocks steer handlers to
store.stats()['count'] and forbid reaching into the store's
record storage. These tests pin both steers: present exactly
when their trigger is declared, silent otherwise.
"""

from __future__ import annotations

import hashlib
import unittest

from freetalon.orchestrator.contract_clauses import (
    _declared_query_routes,
    _declares_health_count,
    extract_clauses,
    format_clauses_block,
    format_replan_clauses_block,
)
from freetalon.orchestrator.repo_index import SpecDocument

HTTP_TEXT = (
    "## HTTP API (`server.py`)\n"
    "\n"
    "| route                | success | errors |\n"
    "|----------------------|---------|--------|\n"
    "| `GET /health`        | `200` `{\"status\": \"ok\", \"count\": <total records>}` | |\n"
    "| `GET /stats`         | `200` -> the `stats` aggregate | |\n"
    "| `GET /records/recent` | `200` `{\"records\": [public views]}` | `400` bad `limit` |\n"
    "\n"
    "`GET /stats` accepts one query parameter, `source`; any other "
    "query parameter is ignored. `GET /records/recent` accepts one "
    "query parameter, `limit` (a decimal integer); any other query "
    "parameter is ignored.\n"
)

STORE_TEXT = (
    "## Store API (`store.py`) and exceptions\n"
    "\n"
    "- `stats(source=None)` -> the aggregate dict (shape below).\n"
    "\n"
    "```json\n"
    "{\"source\": null, \"count\": 0, \"by_level\": {}}\n"
    "```\n"
)

HTTP_CLAUSE = {
    "id": "C08-http-api",
    "spec": "freetalon/logstream/CONTRACT.md",
    "heading": "HTTP API (`server.py`)",
    "text": HTTP_TEXT,
    "declared_files": ["freetalon/logstream/server.py"],
    "method_surface": False,
}

STORE_CLAUSE = {
    "id": "C05-store-api",
    "spec": "freetalon/logstream/CONTRACT.md",
    "heading": "Store API (`store.py`) and exceptions",
    "text": STORE_TEXT,
    "declared_files": ["freetalon/logstream/store.py"],
    "method_surface": False,
}

NO_QUERY_HTTP_CLAUSE = {
    "id": "C08-http-api",
    "spec": "freetalon/logstream/CONTRACT.md",
    "heading": "HTTP API (`server.py`)",
    "text": (
        "## HTTP API (`server.py`)\n"
        "\n"
        "| route         | success |\n"
        "|---------------|---------|\n"
        "| `GET /health` | `200` |\n"
    ),
    "declared_files": [],
    "method_surface": False,
}

PLAIN_CLAUSE = {
    "id": "C01-roles",
    "spec": "freetalon/logstream/CONTRACT.md",
    "heading": "Roles",
    "text": "## Roles\n",
    "declared_files": [],
    "method_surface": False,
}


def _spec(text: str, path: str = "freetalon/logstream/CONTRACT.md") -> SpecDocument:
    raw = text.encode("utf-8")
    return SpecDocument(
        path=path,
        sha256=hashlib.sha256(raw).hexdigest(),
        byte_count=len(raw),
        text=text,
    )


class DeclaredQueryRoutesTests(unittest.TestCase):
    def test_finds_both_query_bearing_routes(self):
        found = _declared_query_routes([HTTP_CLAUSE])
        self.assertEqual(
            [(route, param) for _, route, param in found],
            [("/stats", "source"), ("/records/recent", "limit")],
        )

    def test_route_table_alone_declares_nothing(self):
        self.assertEqual(_declared_query_routes([NO_QUERY_HTTP_CLAUSE]), [])

    def test_plain_clause_declares_nothing(self):
        self.assertEqual(_declared_query_routes([PLAIN_CLAUSE]), [])


    def test_line_wrapped_query_sentence_is_found(self):
        wrapped = dict(HTTP_CLAUSE)
        wrapped["text"] = HTTP_TEXT.replace(
            "accepts one query parameter, `source`",
            "accepts one query\nparameter, `source`",
        )
        found = _declared_query_routes([wrapped])
        self.assertEqual(
            [(route, param) for _, route, param in found],
            [("/stats", "source"), ("/records/recent", "limit")],
        )


class QueryRoutingGuidanceTests(unittest.TestCase):
    def test_clauses_block_steers_parsed_path_routing(self):
        block = format_clauses_block([STORE_CLAUSE, HTTP_CLAUSE])
        self.assertIn("QUERY-STRING ROUTING", block)
        self.assertIn("/stats?source=", block)
        self.assertIn("/records/recent?limit=", block)
        self.assertIn("urlparse(self.path).path", block)
        self.assertIn("path = self.path", block)
        self.assertIn("query-carrying request", block)
        self.assertIn("EACH query-bearing route", block)

    def test_clauses_block_silent_without_query_routes(self):
        block = format_clauses_block([PLAIN_CLAUSE, NO_QUERY_HTTP_CLAUSE])
        self.assertNotIn("QUERY-STRING ROUTING", block)

    def test_replan_block_steers_parsed_path_routing(self):
        block = format_replan_clauses_block([HTTP_CLAUSE], ["C08-http-api"])
        self.assertIn("QUERY-STRING ROUTING", block)
        self.assertIn("urlparse(self.path).path", block)

    def test_replan_block_silent_without_query_routes(self):
        block = format_replan_clauses_block([PLAIN_CLAUSE], [])
        self.assertNotIn("QUERY-STRING ROUTING", block)


class HealthCountGuidanceTests(unittest.TestCase):
    def test_declares_health_count_for_logstream_shape(self):
        self.assertTrue(_declares_health_count([STORE_CLAUSE, HTTP_CLAUSE]))

    def test_health_route_without_stats_declares_nothing(self):
        self.assertFalse(_declares_health_count([HTTP_CLAUSE]))

    def test_stats_without_health_route_declares_nothing(self):
        self.assertFalse(_declares_health_count([STORE_CLAUSE]))

    def test_clauses_block_steers_public_count_api(self):
        block = format_clauses_block([STORE_CLAUSE, HTTP_CLAUSE])
        self.assertIn("HEALTH COUNT", block)
        self.assertIn("store.stats()['count']", block)
        self.assertIn("store.records", block)
        self.assertIn("store._records", block)

    def test_clauses_block_silent_without_health_count(self):
        block = format_clauses_block([STORE_CLAUSE, PLAIN_CLAUSE])
        self.assertNotIn("HEALTH COUNT", block)

    def test_replan_block_steers_public_count_api(self):
        block = format_replan_clauses_block(
            [STORE_CLAUSE, HTTP_CLAUSE], ["C08-http-api"]
        )
        self.assertIn("HEALTH COUNT", block)
        self.assertIn("store.stats()['count']", block)

    def test_replan_block_silent_without_health_count(self):
        block = format_replan_clauses_block([PLAIN_CLAUSE], [])
        self.assertNotIn("HEALTH COUNT", block)


class EndToEndTests(unittest.TestCase):
    def test_both_steers_render_from_real_contract_shape(self):
        spec = _spec(
            "# Log stream -- module contract\n\n" + STORE_TEXT + "\n" + HTTP_TEXT
        )
        clauses = extract_clauses(spec)
        block = format_clauses_block(clauses)
        self.assertIn("QUERY-STRING ROUTING", block)
        self.assertIn("HEALTH COUNT", block)


if __name__ == "__main__":
    unittest.main()
