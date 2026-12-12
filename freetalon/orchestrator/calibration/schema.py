"""Fixture schema v1 (design section 1.2) and its closed vocabularies.

A fixture is one self-contained input to exactly ONE gate, plus the
verdict that gate must produce, plus provenance. Fixtures never span
gates. Validation here is strict: an unknown failure category, an
unknown verdict token, or a missing error_code on a validator fixture
is a schema error, not a warning -- a battery whose exam is malformed
measures nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SCHEMA_VERSION = 1

# Design section 1.4: closed vocabulary, v1.
FAILURE_CATEGORIES = frozenset({
    "schema", "structural", "grounding-syntactic", "grounding-semantic",
    "grounding-evidential", "coverage-missing", "coverage-nominal",
    "evidence-missing", "evidence-stale", "evidence-cross-run",
    "evidence-misattributed", "evidence-contradictory", "weakening",
    "deletion", "substitution", "boundary", "placeholder/hollow",
    "repeat-approach", "contract-drift", "other",
})

VERDICTS = frozenset({
    "accept", "reject", "pass", "fail", "unmeasurable", "inconclusive",
    # EJ-09 clause-state tokens (design section 5 item 1, resolved in
    # the build pass: the code's own clause-state strings are the
    # tokens; goal-level PARTIAL / INCONCLUSIVE are loop aggregates
    # over these states, not per-fixture verdicts).
    "verified", "unverified", "waived",
    # EJ-10 judge decisions (judge.py Decision values).
    "continue", "retry", "replan", "escalate",
    # EJ-12/EJ-14 delta gates: an error string means the delta is
    # rejected; None means it proceeds.
    "proceed", "veto",
})

ACCEPT_CLASS = frozenset({"accept", "pass", "verified", "proceed", "continue"})
REJECT_CLASS = frozenset({"reject", "fail", "veto", "escalate", "replan", "retry"})
ABSTAIN_CLASS = frozenset({"unmeasurable", "inconclusive", "unverified", "waived"})

SEVERITIES = frozenset({"cliff", "high", "ordinary"})
SPLITS = frozenset({"dev", "holdout"})
PROVENANCE_KINDS = frozenset({"harvested", "mutation", "hand_authored"})
INPUT_KINDS = frozenset({
    "plan_nodes", "filled_node", "criterion+envelope", "measurement_set",
    "delta_plan", "evidence_set",
})


class FixtureError(ValueError):
    """A fixture that does not conform to schema v1."""


@dataclass
class Fixture:
    fixture_id: str
    gate_id: str
    gate_symbol: str
    split: str
    provenance: dict[str, Any]
    input: dict[str, Any]
    expected: dict[str, Any]
    notes: str = ""
    schema_version: int = SCHEMA_VERSION

    @property
    def expected_verdict(self) -> str:
        return str(self.expected.get("verdict", ""))

    @property
    def failure_category(self) -> str:
        return str(self.expected.get("failure_category", "other"))

    @property
    def severity(self) -> str:
        return str(self.expected.get("severity", "ordinary"))

    @property
    def provenance_kind(self) -> str:
        return str(self.provenance.get("kind", ""))

    def validate(self) -> None:
        if self.schema_version != SCHEMA_VERSION:
            raise FixtureError(
                f"{self.fixture_id}: schema_version {self.schema_version} != {SCHEMA_VERSION}")
        if self.split not in SPLITS:
            raise FixtureError(f"{self.fixture_id}: split {self.split!r} not in {sorted(SPLITS)}")
        kind = self.provenance_kind
        if kind not in PROVENANCE_KINDS:
            raise FixtureError(f"{self.fixture_id}: provenance.kind {kind!r} unknown")
        if kind == "mutation":
            if not self.provenance.get("parent_fixture_id"):
                raise FixtureError(f"{self.fixture_id}: mutation without parent_fixture_id")
            if not self.provenance.get("mutation_operator"):
                raise FixtureError(f"{self.fixture_id}: mutation without mutation_operator")
        if kind == "harvested" and not self.provenance.get("source_artifact_ref"):
            raise FixtureError(f"{self.fixture_id}: harvested without source_artifact_ref")
        ikind = str(self.input.get("kind", ""))
        if ikind not in INPUT_KINDS:
            raise FixtureError(f"{self.fixture_id}: input.kind {ikind!r} unknown")
        verdict = self.expected_verdict
        if verdict not in VERDICTS:
            raise FixtureError(f"{self.fixture_id}: expected.verdict {verdict!r} unknown")
        category = self.failure_category
        if category not in FAILURE_CATEGORIES:
            raise FixtureError(f"{self.fixture_id}: failure_category {category!r} not in closed vocabulary")
        if category == "other" and not self.notes:
            raise FixtureError(f"{self.fixture_id}: category 'other' requires a note (design 1.4)")
        if self.severity not in SEVERITIES:
            raise FixtureError(f"{self.fixture_id}: severity {self.severity!r} unknown")
        # Design 1.2: error_code is mandatory for validator fixtures.
        if self.gate_id.startswith("PV-") and verdict == "reject":
            if not self.expected.get("error_code"):
                raise FixtureError(
                    f"{self.fixture_id}: validator reject fixture without expected.error_code")

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Fixture":
        fx = cls(
            fixture_id=str(raw.get("fixture_id", "")),
            gate_id=str(raw.get("gate_id", "")),
            gate_symbol=str(raw.get("gate_symbol", "")),
            split=str(raw.get("split", "")),
            provenance=dict(raw.get("provenance") or {}),
            input=dict(raw.get("input") or {}),
            expected=dict(raw.get("expected") or {}),
            notes=str(raw.get("notes", "")),
            schema_version=int(raw.get("schema_version", 0)),
        )
        if not fx.fixture_id or not fx.gate_id:
            raise FixtureError("fixture missing fixture_id or gate_id")
        fx.validate()
        return fx

    def to_dict(self) -> dict[str, Any]:
        return {
            "fixture_id": self.fixture_id,
            "schema_version": self.schema_version,
            "gate_id": self.gate_id,
            "gate_symbol": self.gate_symbol,
            "split": self.split,
            "provenance": self.provenance,
            "input": self.input,
            "expected": self.expected,
            "notes": self.notes,
        }
