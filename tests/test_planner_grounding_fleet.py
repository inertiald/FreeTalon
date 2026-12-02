"""Planner grounding on fleet hosts (BACKLOG #85, fleet gate 2026-12-02).

The S7 fleet-gate re-run scored 7/17 on a fleet node against 17/17
on seeker7 at the same pinned head. The planner's grounding indexed
the node's PROFILE repo (an older checkout with no freetalon/notes/
package) instead of the exam worktree at the pinned head: a fill
target naming the worktree's freetalon/notes/store.py was silently
transplanted into the profile root by its repo-relative tail, its
standing source read as missing, and the only grounded "store" in
the profile index was freetalon/pairing/store.py — whose content
the model then reproduced as the notes store, after which chunked
emission aborted node-3's fill on ungrounded imports judged against
those pairing symbols.

These tests reproduce that shape with two synthetic trees — a
profile tree (pairing only) and a worktree tree (notes + pairing) —
and pin the fixed behavior:

- the repo index resolves a dotted module by its exact dotted path
  only; a tree without the module answers None, never a same-stem
  substitute from a different package;
- a plan target that exists on disk is honored as-is, never
  transplanted into a different root (the legacy transplant remains
  for paths that do not exist as-is — the CI fixture case);
- fill import grounding judges a dotted import against the target's
  own tree first (package-local), so valid imports pass on their
  real definitions and cross-package names fail loud.
"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from freetalon.orchestrator.planner import (
    _fill_import_grounding_errors,
    _resolve_plan_target,
    _standing_source_for,
)
from freetalon.orchestrator.repo_index import build_repo_index

PAIRING_STORE = (
    "class PairingStore:\n    pass\n\n"
    "class CodeAlreadyClaimed(Exception):\n    pass\n"
)
NOTES_STORE = (
    "class NoteStore:\n    pass\n\n"
    "class NotesError(Exception):\n    pass\n\n"
    "class InvalidNote(NotesError):\n    pass\n\n"
    "class NoteNotFound(NotesError):\n    pass\n"
)


def _tree(base: Path, *, with_notes: bool) -> Path:
    package = base / "freetalon"
    (package / "pairing").mkdir(parents=True)
    (package / "__init__.py").write_text("", encoding="utf-8")
    (package / "pairing" / "__init__.py").write_text("", encoding="utf-8")
    (package / "pairing" / "store.py").write_text(
        PAIRING_STORE, encoding="utf-8"
    )
    if with_notes:
        (package / "notes").mkdir()
        (package / "notes" / "__init__.py").write_text("", encoding="utf-8")
        (package / "notes" / "store.py").write_text(
            NOTES_STORE, encoding="utf-8"
        )
    return base


class FleetGroundingFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        base = Path(self._tmp.name)
        # The node's profile repo: an older checkout, pairing only.
        self.profile = _tree(base / "profile", with_notes=False)
        # The exam worktree at the pinned head: notes + pairing.
        self.worktree = _tree(base / "worktree", with_notes=True)
        self.wt_notes_store = (
            self.worktree / "freetalon" / "notes" / "store.py"
        )
        self.wt_notes_server = (
            self.worktree / "freetalon" / "notes" / "server.py"
        )


class IndexResolutionTests(FleetGroundingFixture):
    def test_worktree_index_resolves_notes_store_exactly(self) -> None:
        index = build_repo_index(self.worktree)
        self.assertEqual(
            index.module_relpath("freetalon.notes.store"),
            "freetalon/notes/store.py",
        )
        self.assertEqual(
            index.module_relpath("freetalon.pairing.store"),
            "freetalon/pairing/store.py",
        )
        self.assertEqual(
            index.module_relpath("freetalon.notes"),
            "freetalon/notes/__init__.py",
        )

    def test_profile_index_never_substitutes_pairing_store(self) -> None:
        index = build_repo_index(self.profile)
        # The stem inventory still knows the only store.py it has —
        # that is an inventory fact, not a resolution.
        self.assertEqual(
            index.modules.get("store"), ["freetalon/pairing/store.py"]
        )
        # Dotted resolution of a module the tree does not carry is
        # None: never the same-stem pairing file.
        self.assertIsNone(index.module_relpath("freetalon.notes.store"))
        self.assertEqual(
            index.module_relpath("freetalon.pairing.store"),
            "freetalon/pairing/store.py",
        )


class TargetResolutionTests(FleetGroundingFixture):
    def test_existing_worktree_target_is_honored_not_transplanted(
        self,
    ) -> None:
        resolved = _resolve_plan_target(
            str(self.wt_notes_store), self.profile
        )
        self.assertEqual(resolved, self.wt_notes_store)

    def test_standing_source_reads_the_worktree_file(self) -> None:
        source = _standing_source_for(
            str(self.wt_notes_store), [], self.profile
        )
        self.assertIsNotNone(source)
        self.assertIn("class NoteStore", source or "")

    def test_nonexistent_absolute_target_keeps_legacy_transplant(
        self,
    ) -> None:
        # The CI fixture case the transplant exists for: the named
        # checkout is absent, so the path reads this root's copy.
        ghost = "/nonexistent-fixture-checkout/freetalon/notes/store.py"
        resolved = _resolve_plan_target(ghost, self.profile)
        self.assertEqual(
            resolved, self.profile / "freetalon" / "notes" / "store.py"
        )

    def test_relative_target_resolves_under_root(self) -> None:
        resolved = _resolve_plan_target(
            "freetalon/pairing/store.py", self.profile
        )
        self.assertEqual(
            resolved, self.profile / "freetalon" / "pairing" / "store.py"
        )


class FillImportGroundingTests(FleetGroundingFixture):
    def _errors(self, content: str, dicts: list | None = None) -> list[str]:
        return _fill_import_grounding_errors(
            content,
            str(self.wt_notes_server),
            dicts or [],
            [],
            self.profile,
            None,
        )

    def test_valid_import_judged_against_worktree_module(self) -> None:
        errors = self._errors(
            "from freetalon.notes.store import NoteStore, NotesError\n"
        )
        self.assertEqual(errors, [])

    def test_pairing_name_imported_from_notes_store_fails_loud(
        self,
    ) -> None:
        errors = self._errors(
            "from freetalon.notes.store import PairingStore\n"
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("PairingStore", errors[0])
        # Judged against the notes module's real definitions — the
        # pairing module's symbols are not offered as its content.
        self.assertIn("NoteStore", errors[0])
        self.assertNotIn("CodeAlreadyClaimed is imported", errors[0])

    def test_pairing_only_name_from_notes_store_fails_loud(self) -> None:
        errors = self._errors(
            "from freetalon.notes.store import CodeAlreadyClaimed\n"
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("CodeAlreadyClaimed", errors[0])

    def test_prior_fill_overlay_resolves_package_locally(self) -> None:
        # Node-2's fill of the worktree notes store (the module does
        # not exist under the configured root at all) is the text
        # node-3's imports are judged against.
        fill = {
            "inputs": {
                "file_path": str(self.wt_notes_store),
                "content": NOTES_STORE,
            }
        }
        errors = self._errors(
            "from freetalon.notes.store import NoteStore, NoteNotFound\n",
            dicts=[fill],
        )
        self.assertEqual(errors, [])

    def test_wrong_fill_content_is_judged_as_itself(self) -> None:
        # The fleet failure's second half: a fill that wrote pairing
        # content into the notes store is judged as that content —
        # an import of the real notes names fails loud against it,
        # naming what the fill actually defines.
        fill = {
            "inputs": {
                "file_path": str(self.wt_notes_store),
                "content": PAIRING_STORE,
            }
        }
        errors = self._errors(
            "from freetalon.notes.store import NoteStore\n",
            dicts=[fill],
        )
        self.assertEqual(len(errors), 1)
        self.assertIn("NoteStore", errors[0])
        self.assertIn("PairingStore", errors[0])


if __name__ == "__main__":
    unittest.main()
