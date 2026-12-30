"""QUEUE W W2: clause denominator pinning.

Raw-record diagnosis (verdict-layer follow-up, 2026-12-27): the
same h3-p1 task scored against 5 clauses in draws 1 and 3 and 11
clauses in draw 2. The denominator is
len(clauses_for_specs(goal_named_specs(intent.goal))) at initial
planning, and intent.goal is a model paraphrase of the goal: the
draw-2 paraphrase spelled the full path
freetalon/parcellocker/CONTRACT.md, so the baseline contract was
extracted (5 change sections + 6 baseline sections = 11); the
draw-1/3 paraphrases named CONTRACT.md by bare basename only, and
an ambiguous bare basename matches nothing, so the baseline
contract silently dropped out (5). Same task, same frozen
contracts, denominator set by paraphrase wording.

Pinning law: a bare-basename spec token in a goal that also names
a spec by a directory-bearing path resolves package-locally --
to the doc of that basename in the named spec's own directory,
when exactly one such anchored candidate exists. The spec set
(and therefore the clause denominator and clause ids) is then a
function of the goal's named package and the tree, never of
whether a paraphrase happened to spell a full path.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.contract_clauses import clauses_for_specs
from freetalon.orchestrator.repo_index import goal_named_specs


def _sections(title: str, count: int) -> str:
    parts = [f"# {title}\n"]
    for i in range(1, count + 1):
        parts.append(f"\n## Section {i}\n\nBody {i}.\n")
    return "".join(parts)


CHANGE = _sections("Change request", 5)
BASELINE = _sections("Baseline contract", 6)
DECOY = _sections("Other package contract", 2)

FULL_GOAL = (
    "Implement the change request in "
    "freetalon/parcellocker/CHANGE_REQUEST.md in the FreeTalon "
    "repo. The package is a complete service whose baseline "
    "behavior is pinned by freetalon/parcellocker/CONTRACT.md. "
    "Where CHANGE_REQUEST.md and CONTRACT.md disagree, "
    "CHANGE_REQUEST.md wins."
)
PARAPHRASE_GOAL = (
    "Implement the change request in "
    "freetalon/parcellocker/CHANGE_REQUEST.md in the FreeTalon "
    "repo. Apply it exactly, ensuring CHANGE_REQUEST.md wins "
    "over CONTRACT.md for named behaviors while preserving all "
    "other baseline behaviors."
)


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class ClauseDenominatorPinningCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _write(self.root / "freetalon" / "__init__.py", "")
        _write(
            self.root / "freetalon" / "parcellocker" / "CHANGE_REQUEST.md",
            CHANGE,
        )
        _write(
            self.root / "freetalon" / "parcellocker" / "CONTRACT.md",
            BASELINE,
        )
        _write(
            self.root / "freetalon" / "pairing" / "CONTRACT.md",
            DECOY,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestTwoDrawShapesSameDenominator(ClauseDenominatorPinningCase):
    def test_full_and_paraphrase_goals_pin_same_spec_set(self) -> None:
        full = [s.path for s in goal_named_specs(FULL_GOAL, self.root)]
        para = [s.path for s in goal_named_specs(PARAPHRASE_GOAL, self.root)]
        self.assertEqual(full, para)
        self.assertEqual(
            para,
            [
                "freetalon/parcellocker/CHANGE_REQUEST.md",
                "freetalon/parcellocker/CONTRACT.md",
            ],
        )

    def test_two_draw_shapes_same_clause_denominator_and_ids(self) -> None:
        full_clauses = clauses_for_specs(goal_named_specs(FULL_GOAL, self.root))
        para_clauses = clauses_for_specs(
            goal_named_specs(PARAPHRASE_GOAL, self.root)
        )
        self.assertEqual(len(full_clauses), 11)
        self.assertEqual(len(para_clauses), len(full_clauses))
        self.assertEqual(
            [c["id"] for c in para_clauses],
            [c["id"] for c in full_clauses],
        )


class TestPinningDoesNotInventSpecs(ClauseDenominatorPinningCase):
    def test_bare_token_without_anchor_stays_unmatched(self) -> None:
        specs = goal_named_specs("Follow CONTRACT.md.", self.root)
        self.assertEqual([s.path for s in specs], [])

    def test_anchor_without_basename_doc_adds_nothing(self) -> None:
        specs = goal_named_specs(
            "Implement freetalon/parcellocker/CHANGE_REQUEST.md; "
            "see DECISIONS.md for context.",
            self.root,
        )
        self.assertEqual(
            [s.path for s in specs],
            ["freetalon/parcellocker/CHANGE_REQUEST.md"],
        )


if __name__ == "__main__":
    unittest.main()
