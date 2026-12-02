"""BACKLOG #78: goal_named_specs basename-fallback hardening.

CPU #70 root cause: the exam goal named the worktree's notes specs
(freetalon/notes/CONTRACT.md + freetalon/notes/CHANGE_REQUEST.md),
but FREETALON_REPO_ROOT pointed at the main checkout, which has no
freetalon/notes/. The basename fallback silently matched
CONTRACT.md to freetalon/pairing/CONTRACT.md — a different package —
and planning grounded on the wrong contract. CPU #72 fixed the
launcher; these tests pin the code seam itself:

- in-tree notes specs resolve exactly as before;
- a package-local basename match is preferred over a cross-package
  one;
- a directory-bearing token that would resolve only by
  substituting a spec from a different package fails loud
  (SpecContextError naming both candidates) instead of silently
  resolving;
- bare-basename behavior is unchanged (unique resolves, ambiguous
  matches nothing).
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.repo_index import (
    SpecContextError,
    goal_named_specs,
)

NOTES_CONTRACT = "# Notes contract (fixture)\n\nThe notes spec.\n"
NOTES_CHANGE = "# Notes change request (fixture)\n\nChange the notes.\n"
PAIRING_CONTRACT = "# Pairing contract (fixture)\n\nThe pairing spec.\n"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class NotesTreeCase(unittest.TestCase):
    """A tree WITH the notes package, mirroring the exam worktree."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _write(self.root / "freetalon" / "__init__.py", "")
        _write(
            self.root / "freetalon" / "notes" / "CONTRACT.md",
            NOTES_CONTRACT,
        )
        _write(
            self.root / "freetalon" / "notes" / "CHANGE_REQUEST.md",
            NOTES_CHANGE,
        )
        _write(
            self.root / "freetalon" / "pairing" / "CONTRACT.md",
            PAIRING_CONTRACT,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()


class TestInTreeNotesSpecsResolveAsBefore(NotesTreeCase):
    def test_notes_specs_resolve_by_full_path(self) -> None:
        specs = goal_named_specs(
            "Implement per freetalon/notes/CONTRACT.md and "
            "freetalon/notes/CHANGE_REQUEST.md exactly.",
            self.root,
        )
        self.assertEqual(
            [s.path for s in specs],
            [
                "freetalon/notes/CHANGE_REQUEST.md",
                "freetalon/notes/CONTRACT.md",
            ],
        )
        by_path = {s.path: s.text for s in specs}
        self.assertEqual(
            by_path["freetalon/notes/CONTRACT.md"], NOTES_CONTRACT
        )
        self.assertEqual(
            by_path["freetalon/notes/CHANGE_REQUEST.md"], NOTES_CHANGE
        )

    def test_package_local_basename_is_preferred(self) -> None:
        # "notes/CONTRACT.md" is not a repo-relative path, and two
        # CONTRACT.md files exist; the one in the goal's own
        # package (notes) wins over the cross-package pairing one.
        specs = goal_named_specs(
            "Implement per notes/CONTRACT.md exactly.", self.root
        )
        self.assertEqual(
            [s.path for s in specs], ["freetalon/notes/CONTRACT.md"]
        )
        self.assertEqual(specs[0].text, NOTES_CONTRACT)


class TestCrossPackageSubstitutionFailsLoud(unittest.TestCase):
    """The CPU #70 shape: the root has NO freetalon/notes/ tree."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        _write(self.root / "freetalon" / "__init__.py", "")
        _write(
            self.root / "freetalon" / "pairing" / "CONTRACT.md",
            PAIRING_CONTRACT,
        )

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_notes_contract_token_fails_loud(self) -> None:
        with self.assertRaises(SpecContextError) as caught:
            goal_named_specs(
                "Implement per freetalon/notes/CONTRACT.md and "
                "freetalon/notes/CHANGE_REQUEST.md exactly.",
                self.root,
            )
        message = str(caught.exception)
        # Both candidates are named: the requested notes path and
        # the pairing substitute that used to resolve silently.
        self.assertIn("freetalon/notes/CONTRACT.md", message)
        self.assertIn("freetalon/pairing/CONTRACT.md", message)
        self.assertIn("different package", message)

    def test_bare_basename_behavior_unchanged(self) -> None:
        # A bare token names no package: the unique-basename
        # resolution that predates the hardening still applies.
        specs = goal_named_specs("Follow CONTRACT.md.", self.root)
        self.assertEqual(
            [s.path for s in specs], ["freetalon/pairing/CONTRACT.md"]
        )


if __name__ == "__main__":
    unittest.main()
