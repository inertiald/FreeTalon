"""Hermetic unit tests for scripts/worktree_branch_audit.py."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from scripts import worktree_branch_audit as wba


def _git_env() -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "FreeTalon Test",
            "GIT_AUTHOR_EMAIL": "test@freetalon.local",
            "GIT_COMMITTER_NAME": "FreeTalon Test",
            "GIT_COMMITTER_EMAIL": "test@freetalon.local",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }
    )
    return env


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=_git_env(),
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo_with_origin(tmp: Path) -> tuple[Path, Path]:
    """Create a bare origin + local clone with `main` and `origin/main`."""
    origin = tmp / "origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "-b", "main")

    repo = tmp / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "remote", "add", "origin", str(origin))
    (repo / "README.md").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "README.md")
    _git(repo, "commit", "-m", "initial commit")
    _git(repo, "push", "-u", "origin", "main")
    return repo, origin


class TestWorktreeBranchAudit(unittest.TestCase):
    def test_dry_run_classifies_all_states_without_mutating(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = _init_repo_with_origin(tmp)

            # 1. Direct ancestor branch (merged cleanly into main)
            _git(repo, "checkout", "-b", "dev/landed-ancestor")
            (repo / "ancestor.txt").write_text("ok\n", encoding="utf-8")
            _git(repo, "add", "ancestor.txt")
            _git(repo, "commit", "-m", "landed ancestor work")
            _git(repo, "checkout", "main")
            _git(repo, "merge", "--ff-only", "dev/landed-ancestor")
            _git(repo, "push", "origin", "main")

            # 2. Patch-equivalent branch (same diff cherry-picked onto main)
            _git(repo, "checkout", "-b", "dev/rebased-landed", "HEAD~1")
            (repo / "rebased.txt").write_text("same patch\n", encoding="utf-8")
            _git(repo, "add", "rebased.txt")
            _git(repo, "commit", "-m", "patch before rebase")
            rebased_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "checkout", "main")
            _git(repo, "cherry-pick", rebased_sha)
            _git(repo, "push", "origin", "main")

            # 3. Unique unlanded branch
            _git(repo, "checkout", "-b", "dev/unique-feature")
            (repo / "unique.py").write_text("x = 42\n", encoding="utf-8")
            _git(repo, "add", "unique.py")
            _git(repo, "commit", "-m", "unique unlanded commit")
            _git(repo, "checkout", "main")

            # 4. Worktree for landed ancestor (clean, prunable)
            wt_clean = tmp / "wt-clean"
            _git(repo, "worktree", "add", str(wt_clean), "dev/landed-ancestor")

            # 5. Dirty worktree on a landed branch (must NOT be pruned)
            _git(repo, "branch", "dev/dirty-landed", "origin/main")
            wt_dirty = tmp / "wt-dirty"
            _git(repo, "worktree", "add", str(wt_dirty), "dev/dirty-landed")
            (wt_dirty / "untracked.tmp").write_text("wip\n", encoding="utf-8")

            # 6. Locked worktree on a landed detached HEAD (must NOT be pruned)
            wt_locked = tmp / "wt-locked"
            _git(repo, "worktree", "add", "--detach", str(wt_locked), "origin/main")
            _git(repo, "worktree", "lock", str(wt_locked))

            # 7. Missing worktree directory (prunable)
            wt_missing = tmp / "wt-missing"
            _git(repo, "worktree", "add", "--detach", str(wt_missing), "origin/main")
            shutil.rmtree(wt_missing)

            report = wba.audit_and_prune(repo, base_ref="origin/main", apply=False)
            self.assertFalse(report.applied)
            self.assertEqual(report.before, report.after)
            self.assertEqual(report.before.worktrees_total, 5)

            br_map = {b.name: b for b in report.branches}
            self.assertEqual(br_map["main"].classification, wba.CLASS_PROTECTED)
            self.assertEqual(
                br_map["dev/landed-ancestor"].classification,
                wba.CLASS_LANDED_ANCESTOR,
            )
            self.assertEqual(
                br_map["dev/rebased-landed"].classification,
                wba.CLASS_LANDED_PATCH_EQUIVALENT,
            )
            self.assertEqual(
                br_map["dev/unique-feature"].classification,
                wba.CLASS_UNIQUE_UNLANDED,
            )
            self.assertEqual(len(br_map["dev/unique-feature"].unique_commits), 1)
            self.assertEqual(
                br_map["dev/unique-feature"].touched_files, ("unique.py",)
            )
            self.assertEqual(
                br_map["dev/dirty-landed"].classification,
                wba.CLASS_DIRTY_OR_UNPROVEN,
            )

            wt_map = {Path(w.path).name: w for w in report.worktrees}
            self.assertEqual(wt_map["repo"].classification, wba.CLASS_PROTECTED)
            self.assertEqual(
                wt_map["wt-clean"].classification, wba.CLASS_LANDED_ANCESTOR
            )
            self.assertTrue(wt_map["wt-clean"].can_prune)
            self.assertEqual(
                wt_map["wt-dirty"].classification, wba.CLASS_DIRTY_OR_UNPROVEN
            )
            self.assertFalse(wt_map["wt-dirty"].can_prune)
            self.assertEqual(
                wt_map["wt-locked"].classification, wba.CLASS_PROTECTED
            )
            self.assertFalse(wt_map["wt-locked"].can_prune)
            self.assertEqual(
                wt_map["wt-missing"].classification, wba.CLASS_MISSING_WORKTREE
            )
            self.assertTrue(wt_map["wt-missing"].can_prune)

            # Dry-run must leave everything intact
            self.assertTrue(wt_clean.exists())
            self.assertTrue(wt_dirty.exists())
            self.assertTrue(wt_locked.exists())

    def test_apply_prunes_only_provably_landed_and_preserves_unique_dirty_locked(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = _init_repo_with_origin(tmp)

            # Landed ancestor branch + clean worktree
            _git(repo, "branch", "dev/old-landed", "origin/main")
            wt_old = tmp / "wt-old"
            _git(repo, "worktree", "add", str(wt_old), "dev/old-landed")

            # Patch-equivalent branch (not ancestor)
            _git(repo, "checkout", "-b", "dev/cherry-landed")
            (repo / "c.txt").write_text("cherry\n", encoding="utf-8")
            _git(repo, "add", "c.txt")
            _git(repo, "commit", "-m", "cherry work")
            c_sha = _git(repo, "rev-parse", "HEAD")
            _git(repo, "checkout", "main")
            (repo / "other.txt").write_text("other\n", encoding="utf-8")
            _git(repo, "add", "other.txt")
            _git(repo, "commit", "-m", "advance main")
            _git(repo, "cherry-pick", c_sha)
            _git(repo, "push", "origin", "main")

            # Unique unlanded branch + clean worktree
            _git(repo, "checkout", "-b", "dev/keep-unique")
            (repo / "u.txt").write_text("keep\n", encoding="utf-8")
            _git(repo, "add", "u.txt")
            _git(repo, "commit", "-m", "keep me")
            _git(repo, "checkout", "main")
            wt_unique = tmp / "wt-unique"
            _git(repo, "worktree", "add", str(wt_unique), "dev/keep-unique")

            # Dirty worktree on landed branch
            _git(repo, "branch", "dev/keep-dirty", "origin/main")
            wt_dirty = tmp / "wt-dirty"
            _git(repo, "worktree", "add", str(wt_dirty), "dev/keep-dirty")
            (wt_dirty / "README.md").write_text("edited\n", encoding="utf-8")

            # Missing worktree
            wt_gone = tmp / "wt-gone"
            _git(repo, "worktree", "add", "--detach", str(wt_gone), "origin/main")
            shutil.rmtree(wt_gone)

            report = wba.audit_and_prune(repo, base_ref="origin/main", apply=True)
            self.assertTrue(report.applied)
            self.assertEqual(report.before.worktrees_total, 5)
            self.assertEqual(report.after.worktrees_total, 3)  # repo, wt-unique, wt-dirty
            self.assertEqual(report.before.branches_total, 5)
            self.assertEqual(report.after.branches_total, 3)  # main, keep-unique, keep-dirty

            # Verified removals
            self.assertFalse(wt_old.exists())
            remaining_branches = set(
                _git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
            )
            self.assertEqual(
                remaining_branches, {"main", "dev/keep-unique", "dev/keep-dirty"}
            )
            # Preserved untouched
            self.assertTrue(wt_unique.exists())
            self.assertTrue(wt_dirty.exists())
            self.assertEqual(
                (wt_dirty / "README.md").read_text(encoding="utf-8"), "edited\n"
            )
            self.assertTrue(all(a.ok for a in report.actions))

    def test_protected_branches_never_deleted_even_when_ancestor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = _init_repo_with_origin(tmp)
            _git(repo, "branch", "agent-ledger", "origin/main")
            _git(repo, "branch", "release-pin", "origin/main")

            report = wba.audit_and_prune(
                repo,
                base_ref="origin/main",
                apply=True,
                protected_branches=("main", "agent-ledger", "release-pin"),
            )
            self.assertEqual(report.after.branches_total, 3)
            self.assertEqual(len(report.actions), 0)

    def test_detached_unique_worktree_surfaced_and_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = _init_repo_with_origin(tmp)
            wt_det = tmp / "wt-det-unique"
            _git(repo, "worktree", "add", "--detach", str(wt_det), "origin/main")
            (wt_det / "det.txt").write_text("orphan commit\n", encoding="utf-8")
            _git(wt_det, "add", "det.txt")
            _git(wt_det, "commit", "-m", "detached unlanded experiment")

            report = wba.audit_and_prune(repo, base_ref="origin/main", apply=True)
            self.assertTrue(wt_det.exists())
            self.assertEqual(report.after.worktrees_total, 2)
            md = wba.format_markdown_report(report)
            self.assertIn("detached unlanded experiment", md)
            self.assertIn("Detached worktree", md)

    def test_cli_json_and_markdown_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = _init_repo_with_origin(tmp)
            _git(repo, "branch", "dev/done", "origin/main")

            buf_json = io.StringIO()
            with redirect_stdout(buf_json):
                rc = wba.main(["--repo", str(repo), "--base-ref", "origin/main", "--json"])
            self.assertEqual(rc, 0)
            payload = json.loads(buf_json.getvalue())
            self.assertEqual(payload["before"]["branches_total"], 2)
            self.assertFalse(payload["applied"])

            buf_md = io.StringIO()
            with redirect_stdout(buf_md):
                rc2 = wba.main(["--repo", str(repo), "--base-ref", "origin/main"])
            self.assertEqual(rc2, 0)
            self.assertIn("# Worktree & Branch Audit Report", buf_md.getvalue())
            self.assertIn("| Local branches | 2 | 2 | +0 |", buf_md.getvalue())

    def test_invalid_base_ref_returns_error_code_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            repo, _ = _init_repo_with_origin(tmp)
            rc = wba.main(["--repo", str(repo), "--base-ref", "refs/heads/no-such-ref"])
            self.assertEqual(rc, 2)


if __name__ == "__main__":
    unittest.main()
