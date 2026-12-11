"""Verification #8 exact-equality collapse: optional-field steering.

Verification #8's collapse diagnostic (2026-12-11) proved the
6/22 collapses (runs 12, 15, 16 of 18 scored) were one generated
code shape: the store's record validator required the record's
key set to EQUAL the full allowed set
(``set(record.keys()) != allowed_keys`` -> raise), although
CONTRACT.md pins `value` as NOT required and the contract's own
tests ingest records that omit it. The correlation over all 18
worktrees was exact: exact-equality shape <=> collapse, 3/3 and
0/15.

The fix is generation-side steering in the B3 / build-#25 style:
when a contract's field table marks a field NOT required, the
clauses blocks (initial plan and re-plan) state the subset rule
up front -- required subset-of keys subset-of allowed, never an
equality check against a set containing optional fields -- and
require a generated test that ingests a record omitting the
optional field. These tests pin the steer: present exactly when
an optional field is declared, silent otherwise, and never
triggered by tables that carry no required column.
"""

from __future__ import annotations

import hashlib
import unittest

from freetalon.orchestrator.contract_clauses import (
    _declared_optional_fields,
    extract_clauses,
    format_clauses_block,
    format_replan_clauses_block,
)
from freetalon.orchestrator.repo_index import SpecDocument

RECORDS_TEXT = (
    "## Records\n"
    "\n"
    "A record is a JSON object with **exactly** these keys -- no others:\n"
    "\n"
    "| field     | required | rule                                          |\n"
    "|-----------|----------|------------------------------------------------|\n"
    "| `ts`      | yes      | event timestamp, epoch seconds                 |\n"
    "| `source`  | yes      | string, non-empty                              |\n"
    "| `level`   | yes      | one of the level strings below                 |\n"
    "| `message` | yes      | string, at most 1024 chars                     |\n"
    "| `value`   | no       | a metric value: absent or `null` -> stored `null` |\n"
    "\n"
    "Anything else -> `InvalidRecord`.\n"
)

RECORDS_CLAUSE = {
    "id": "C02-records",
    "spec": "freetalon/logstream/CONTRACT.md",
    "heading": "Records",
    "text": RECORDS_TEXT,
    "declared_files": ["freetalon/logstream/store.py"],
    "method_surface": False,
}

ALL_REQUIRED_CLAUSE = {
    "id": "C03-keys",
    "spec": "freetalon/logstream/CONTRACT.md",
    "heading": "Keys",
    "text": (
        "## Keys\n"
        "\n"
        "| field  | required | rule        |\n"
        "|--------|----------|-------------|\n"
        "| `ts`   | yes      | epoch secs  |\n"
        "| `name` | yes      | string      |\n"
    ),
    "declared_files": [],
    "method_surface": False,
}

PUBLIC_VIEW_CLAUSE = {
    "id": "C04-public-view",
    "spec": "freetalon/logstream/CONTRACT.md",
    "heading": "Public view",
    "text": (
        "## Public view\n"
        "\n"
        "| field  | type   | notes        |\n"
        "|--------|--------|--------------|\n"
        "| `ts`   | number | event time   |\n"
        "| `note` | string | may say no   |\n"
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


class DeclaredOptionalFieldsTests(unittest.TestCase):
    def test_finds_the_not_required_field(self):
        found = _declared_optional_fields([RECORDS_CLAUSE])
        self.assertEqual([name for _, name in found], ["value"])

    def test_all_required_table_declares_nothing(self):
        self.assertEqual(_declared_optional_fields([ALL_REQUIRED_CLAUSE]), [])

    def test_table_without_required_column_declares_nothing(self):
        self.assertEqual(_declared_optional_fields([PUBLIC_VIEW_CLAUSE]), [])

    def test_plain_clause_declares_nothing(self):
        self.assertEqual(_declared_optional_fields([PLAIN_CLAUSE]), [])


class OptionalFieldGuidanceTests(unittest.TestCase):
    def test_clauses_block_steers_subset_validation(self):
        block = format_clauses_block([PLAIN_CLAUSE, RECORDS_CLAUSE])
        self.assertIn("OPTIONAL RECORD FIELDS", block)
        self.assertIn("value NOT required", block)
        self.assertIn("required ⊆ keys ⊆ allowed", block)
        self.assertIn("NEVER require the record's key set to equal", block)
        self.assertIn("set(record) != allowed_keys", block)
        self.assertIn("OMITS each optional field", block)

    def test_clauses_block_silent_without_an_optional_field(self):
        block = format_clauses_block([PLAIN_CLAUSE, ALL_REQUIRED_CLAUSE])
        self.assertNotIn("OPTIONAL RECORD FIELDS", block)

    def test_clauses_block_silent_for_non_required_tables(self):
        block = format_clauses_block([PUBLIC_VIEW_CLAUSE])
        self.assertNotIn("OPTIONAL RECORD FIELDS", block)

    def test_replan_block_steers_subset_validation(self):
        block = format_replan_clauses_block(
            [PLAIN_CLAUSE, RECORDS_CLAUSE], ["C02-records"]
        )
        self.assertIn("OPTIONAL RECORD FIELDS", block)
        self.assertIn("required ⊆ keys ⊆ allowed", block)

    def test_replan_block_silent_without_an_optional_field(self):
        block = format_replan_clauses_block([PLAIN_CLAUSE], [])
        self.assertNotIn("OPTIONAL RECORD FIELDS", block)

    def test_end_to_end_from_spec_text(self):
        spec = _spec("# Log stream -- module contract\n\n" + RECORDS_TEXT)
        clauses = extract_clauses(spec)
        block = format_clauses_block(clauses)
        self.assertIn("OPTIONAL RECORD FIELDS", block)
        self.assertIn("value NOT required", block)


if __name__ == "__main__":
    unittest.main()
