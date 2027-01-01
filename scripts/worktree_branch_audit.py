#!/usr/bin/env python3
"""Deterministic git worktree & branch auditor and safe pruner.

Implements the ``BOARD.md`` §6 INTAKE (*Worktree / branch audit on seeker7*)
workflow:

- Audits every local worktree and local branch against a base ref
  (default ``origin/main``) using only verifiable git ancestry and
  patch-equivalence (``git merge-base --is-ancestor`` and ``git cherry``).
- Classifies each entry as:
    * ``PROTECTED`` — primary checkout, base/protected branch, or locked
      worktree (never pruned).
    * ``DIRTY_OR_UNPROVEN`` — uncommitted/untracked changes or git probe
      error (never pruned; zero force-deletion).
    * ``MISSING_WORKTREE`` — worktree admin record whose path no longer
      exists on disk (safe for ``git worktree prune``).
    * ``LANDED_ANCESTOR`` — commit is a direct ancestor of ``base_ref``.
    * ``LANDED_PATCH_EQUIVALENT`` — commit is not a direct ancestor (e.g.
      rebased before fast-forward landing) but ``git cherry`` proves zero
      unlanded patches relative to ``base_ref``.
    * ``UNIQUE_UNLANDED`` — carries one or more patches not present in
      ``base_ref``; never deleted, surfaced with commit subjects and file
      counts so the operator can file each as its own work item first.
- Dry-run by default. ``--apply`` removes only provably landed/dead clean
  unlocked worktrees and local branches, and reports exact before/after
  counts.

Pure Python standard library; zero third-party dependencies.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Iterable, Sequence

DEFAULT_PROTECTED_BRANCHES: frozenset[str] = frozenset(
    {"main", "master", "agent-ledger"}
)

CLASS_PROTECTED = "PROTECTED"
CLASS_DIRTY_OR_UNPROVEN = "DIRTY_OR_UNPROVEN"
CLASS_MISSING_WORKTREE = "MISSING_WORKTREE"
CLASS_LANDED_ANCESTOR = "LANDED_ANCESTOR"
CLASS_LANDED_PATCH_EQUIVALENT = "LANDED_PATCH_EQUIVALENT"
CLASS_UNIQUE_UNLANDED = "UNIQUE_UNLANDED"

PRUNABLE_WORKTREE_CLASSES: frozenset[str] = frozenset(
    {
        CLASS_MISSING_WORKTREE,
        CLASS_LANDED_ANCESTOR,
        CLASS_LANDED_PATCH_EQUIVALENT,
    }
)
PRUNABLE_BRANCH_CLASSES: frozenset[str] = frozenset(
    {CLASS_LANDED_ANCESTOR, CLASS_LANDED_PATCH_EQUIVALENT}
)


class AuditError(RuntimeError):
    """Raised when the target repository or base ref cannot be audited."""


@dataclass(frozen=True)
class UniqueCommit:
    sha: str
    subject: str


@dataclass(frozen=True)
class WorktreeAuditEntry:
    path: str
    head_sha: str
    branch: str | None
    detached: bool
    is_main_worktree: bool
    locked: bool
    prunable_missing: bool
    dirty: bool | None
    classification: str
    reason: str
    unique_commits: tuple[UniqueCommit, ...] = ()
    touched_files: tuple[str, ...] = ()

    @property
    def can_prune(self) -> bool:
        return (
            not self.is_main_worktree
            and not self.locked
            and self.classification in PRUNABLE_WORKTREE_CLASSES
        )


@dataclass(frozen=True)
class BranchAuditEntry:
    name: str
    head_sha: str
    checked_out_at: str | None
    classification: str
    reason: str
    unique_commits: tuple[UniqueCommit, ...] = ()
    touched_files: tuple[str, ...] = ()

    @property
    def can_prune(self) -> bool:
        return self.classification in PRUNABLE_BRANCH_CLASSES


@dataclass(frozen=True)
class AuditCounts:
    worktrees_total: int
    branches_total: int
    worktrees_by_class: dict[str, int]
    branches_by_class: dict[str, int]


@dataclass(frozen=True)
class PruneAction:
    kind: str  # "worktree_prune" | "worktree_remove" | "branch_delete"
    target: str
    classification: str
    ok: bool
    detail: str


@dataclass(frozen=True)
class AuditReport:
    repo_root: str
    base_ref: str
    base_sha: str
    applied: bool
    before: AuditCounts
    after: AuditCounts
    worktrees: tuple[WorktreeAuditEntry, ...] = ()
    branches: tuple[BranchAuditEntry, ...] = ()
    actions: tuple[PruneAction, ...] = ()

    def to_dict(self) -> dict:
        return {
            "repo_root": self.repo_root,
            "base_ref": self.base_ref,
            "base_sha": self.base_sha,
            "applied": self.applied,
            "before": asdict(self.before),
            "after": asdict(self.after),
            "worktrees": [
                {
                    **asdict(w),
                    "can_prune": w.can_prune,
                    "unique_commits": [asdict(c) for c in w.unique_commits],
                    "touched_files": list(w.touched_files),
                }
                for w in self.worktrees
            ],
            "branches": [
                {
                    **asdict(b),
                    "can_prune": b.can_prune,
                    "unique_commits": [asdict(c) for c in b.unique_commits],
                    "touched_files": list(b.touched_files),
                }
                for b in self.branches
            ],
            "actions": [asdict(a) for a in self.actions],
        }


def _run_git(
    repo: Path, args: Sequence[str], *, check: bool = False
) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=False,
    )
    if check and proc.returncode != 0:
        raise AuditError(
            f"git {' '.join(args)} failed (rc={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def _resolve_repo_root(repo: Path) -> Path:
    proc = _run_git(repo, ["rev-parse", "--show-toplevel"])
    if proc.returncode != 0:
        raise AuditError(
            f"Not a git repository: {repo} ({proc.stderr.strip()})"
        )
    return Path(proc.stdout.strip()).resolve()


def _resolve_ref_sha(repo: Path, ref: str) -> str:
    proc = _run_git(repo, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    if proc.returncode != 0:
        raise AuditError(
            f"Base ref {ref!r} could not be resolved to a commit: "
            f"{proc.stderr.strip()}"
        )
    return proc.stdout.strip()


def _parse_worktree_porcelain(text: str) -> list[dict]:
    records: list[dict] = []
    current: dict | None = None
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            if current is not None:
                records.append(current)
                current = None
            continue
        if line.startswith("worktree "):
            if current is not None:
                records.append(current)
            current = {
                "path": line[len("worktree ") :],
                "head": "",
                "branch": None,
                "detached": False,
                "locked": False,
                "prunable": False,
                "bare": False,
            }
        elif current is None:
            continue
        elif line.startswith("HEAD "):
            current["head"] = line[len("HEAD ") :]
        elif line.startswith("branch "):
            ref = line[len("branch ") :]
            if ref.startswith("refs/heads/"):
                current["branch"] = ref[len("refs/heads/") :]
            else:
                current["branch"] = ref
        elif line == "detached":
            current["detached"] = True
        elif line == "bare":
            current["bare"] = True
        elif line == "locked" or line.startswith("locked "):
            current["locked"] = True
        elif line == "prunable" or line.startswith("prunable "):
            current["prunable"] = True
    if current is not None:
        records.append(current)
    return records


def _is_worktree_dirty(wt_path: Path) -> bool | None:
    if not wt_path.exists():
        return None
    proc = _run_git(wt_path, ["status", "--porcelain"])
    if proc.returncode != 0:
        return None
    return bool(proc.stdout.strip())


def _is_ancestor(repo: Path, commit_sha: str, base_sha: str) -> bool | None:
    proc = _run_git(
        repo, ["merge-base", "--is-ancestor", commit_sha, base_sha]
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 1:
        return False
    return None


def _git_cherry_unlanded(
    repo: Path, base_sha: str, head_sha: str
) -> list[str] | None:
    """Return list of commit SHAs in head_sha not patch-equivalent in base_sha.

    Returns ``None`` if ``git cherry`` fails (unproven state).
    """
    proc = _run_git(repo, ["cherry", base_sha, head_sha])
    if proc.returncode != 0:
        return None
    unlanded: list[str] = []
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("+ "):
            unlanded.append(line[2:].strip())
    return unlanded


def _describe_unique_commits(
    repo: Path, base_sha: str, head_sha: str, shas: Sequence[str]
) -> tuple[tuple[UniqueCommit, ...], tuple[str, ...]]:
    commits: list[UniqueCommit] = []
    for sha in shas:
        proc = _run_git(repo, ["log", "-n", "1", "--format=%s", sha])
        subject = proc.stdout.strip() if proc.returncode == 0 else "<unknown>"
        commits.append(UniqueCommit(sha=sha, subject=subject))
    diff_proc = _run_git(
        repo, ["diff", "--name-only", f"{base_sha}...{head_sha}"]
    )
    files: tuple[str, ...] = ()
    if diff_proc.returncode == 0:
        files = tuple(
            sorted(
                ln.strip()
                for ln in diff_proc.stdout.splitlines()
                if ln.strip()
            )
        )
    return tuple(commits), files


def _classify_commit(
    repo: Path, base_sha: str, head_sha: str
) -> tuple[str, str, tuple[UniqueCommit, ...], tuple[str, ...]]:
    if not head_sha:
        return (
            CLASS_DIRTY_OR_UNPROVEN,
            "missing HEAD commit SHA",
            (),
            (),
        )
    anc = _is_ancestor(repo, head_sha, base_sha)
    if anc is True:
        return (
            CLASS_LANDED_ANCESTOR,
            f"commit {head_sha[:10]} is an ancestor of base {base_sha[:10]}",
            (),
            (),
        )
    if anc is None:
        return (
            CLASS_DIRTY_OR_UNPROVEN,
            f"could not verify ancestry for {head_sha[:10]}",
            (),
            (),
        )
    unlanded = _git_cherry_unlanded(repo, base_sha, head_sha)
    if unlanded is None:
        return (
            CLASS_DIRTY_OR_UNPROVEN,
            f"git cherry failed for {head_sha[:10]}",
            (),
            (),
        )
    if not unlanded:
        return (
            CLASS_LANDED_PATCH_EQUIVALENT,
            f"all patches in {head_sha[:10]} are patch-equivalent in base {base_sha[:10]}",
            (),
            (),
        )
    commits, files = _describe_unique_commits(repo, base_sha, head_sha, unlanded)
    return (
        CLASS_UNIQUE_UNLANDED,
        f"{len(commits)} unique unlanded commit(s) not in base {base_sha[:10]}",
        commits,
        files,
    )


def _list_local_branches(repo: Path) -> list[tuple[str, str]]:
    proc = _run_git(
        repo,
        [
            "for-each-ref",
            "--format=%(refname:short)\t%(objectname)",
            "refs/heads",
        ],
        check=True,
    )
    out: list[tuple[str, str]] = []
    for line in proc.stdout.splitlines():
        if not line.strip():
            continue
        name, sha = line.split("\t", 1)
        out.append((name, sha))
    return sorted(out, key=lambda x: x[0])


def _count_entries(
    worktrees: Sequence[WorktreeAuditEntry],
    branches: Sequence[BranchAuditEntry],
) -> AuditCounts:
    wt_counts: dict[str, int] = {}
    for w in worktrees:
        wt_counts[w.classification] = wt_counts.get(w.classification, 0) + 1
    br_counts: dict[str, int] = {}
    for b in branches:
        br_counts[b.classification] = br_counts.get(b.classification, 0) + 1
    return AuditCounts(
        worktrees_total=len(worktrees),
        branches_total=len(branches),
        worktrees_by_class=dict(sorted(wt_counts.items())),
        branches_by_class=dict(sorted(br_counts.items())),
    )


def _scan_repo(
    repo_root: Path,
    base_ref: str,
    base_sha: str,
    protected_branches: frozenset[str],
) -> tuple[tuple[WorktreeAuditEntry, ...], tuple[BranchAuditEntry, ...]]:
    wt_proc = _run_git(repo_root, ["worktree", "list", "--porcelain"], check=True)
    raw_wts = _parse_worktree_porcelain(wt_proc.stdout)

    main_wt_path = str(repo_root)
    if raw_wts:
        main_wt_path = str(Path(raw_wts[0]["path"]).resolve())

    checked_out_branches: dict[str, str] = {}
    worktrees: list[WorktreeAuditEntry] = []

    for idx, rec in enumerate(raw_wts):
        raw_path = Path(rec["path"])
        resolved_str = (
            str(raw_path.resolve()) if raw_path.exists() else str(raw_path)
        )
        is_main = idx == 0 or resolved_str == main_wt_path
        branch = rec["branch"]
        head_sha = rec["head"]
        locked = bool(rec["locked"])
        missing = bool(rec["prunable"]) or not raw_path.exists()

        if branch is not None and not missing:
            checked_out_branches[branch] = resolved_str

        if is_main:
            dirty = _is_worktree_dirty(raw_path)
            worktrees.append(
                WorktreeAuditEntry(
                    path=resolved_str,
                    head_sha=head_sha,
                    branch=branch,
                    detached=bool(rec["detached"]),
                    is_main_worktree=True,
                    locked=locked,
                    prunable_missing=False,
                    dirty=dirty,
                    classification=CLASS_PROTECTED,
                    reason="primary repository checkout",
                )
            )
            continue

        if missing:
            worktrees.append(
                WorktreeAuditEntry(
                    path=resolved_str,
                    head_sha=head_sha,
                    branch=branch,
                    detached=bool(rec["detached"]),
                    is_main_worktree=False,
                    locked=locked,
                    prunable_missing=True,
                    dirty=None,
                    classification=(
                        CLASS_PROTECTED if locked else CLASS_MISSING_WORKTREE
                    ),
                    reason=(
                        "locked worktree (protected even though directory missing)"
                        if locked
                        else "worktree directory missing on disk (prunable)"
                    ),
                )
            )
            continue

        if locked:
            dirty = _is_worktree_dirty(raw_path)
            worktrees.append(
                WorktreeAuditEntry(
                    path=resolved_str,
                    head_sha=head_sha,
                    branch=branch,
                    detached=bool(rec["detached"]),
                    is_main_worktree=False,
                    locked=True,
                    prunable_missing=False,
                    dirty=dirty,
                    classification=CLASS_PROTECTED,
                    reason="worktree is git-locked",
                )
            )
            continue

        if branch in protected_branches:
            dirty = _is_worktree_dirty(raw_path)
            worktrees.append(
                WorktreeAuditEntry(
                    path=resolved_str,
                    head_sha=head_sha,
                    branch=branch,
                    detached=bool(rec["detached"]),
                    is_main_worktree=False,
                    locked=False,
                    prunable_missing=False,
                    dirty=dirty,
                    classification=CLASS_PROTECTED,
                    reason=f"checks out protected branch {branch!r}",
                )
            )
            continue

        dirty = _is_worktree_dirty(raw_path)
        if dirty is True or dirty is None:
            worktrees.append(
                WorktreeAuditEntry(
                    path=resolved_str,
                    head_sha=head_sha,
                    branch=branch,
                    detached=bool(rec["detached"]),
                    is_main_worktree=False,
                    locked=False,
                    prunable_missing=False,
                    dirty=dirty,
                    classification=CLASS_DIRTY_OR_UNPROVEN,
                    reason=(
                        "worktree has uncommitted or untracked changes"
                        if dirty is True
                        else "could not verify worktree cleanliness"
                    ),
                )
            )
            continue

        cls, reason, commits, files = _classify_commit(
            repo_root, base_sha, head_sha
        )
        worktrees.append(
            WorktreeAuditEntry(
                path=resolved_str,
                head_sha=head_sha,
                branch=branch,
                detached=bool(rec["detached"]),
                is_main_worktree=False,
                locked=False,
                prunable_missing=False,
                dirty=False,
                classification=cls,
                reason=reason,
                unique_commits=commits,
                touched_files=files,
            )
        )

    # Map branch -> worktree entry so dirty/locked worktrees protect their branch
    wt_by_branch: dict[str, WorktreeAuditEntry] = {
        w.branch: w for w in worktrees if w.branch is not None
    }

    branches: list[BranchAuditEntry] = []
    for name, head_sha in _list_local_branches(repo_root):
        checked_out_at = checked_out_branches.get(name)
        if name in protected_branches or name == base_ref:
            branches.append(
                BranchAuditEntry(
                    name=name,
                    head_sha=head_sha,
                    checked_out_at=checked_out_at,
                    classification=CLASS_PROTECTED,
                    reason=f"protected branch {name!r}",
                )
            )
            continue

        attached_wt = wt_by_branch.get(name)
        if attached_wt is not None and not attached_wt.can_prune:
            if attached_wt.is_main_worktree:
                branches.append(
                    BranchAuditEntry(
                        name=name,
                        head_sha=head_sha,
                        checked_out_at=checked_out_at,
                        classification=CLASS_PROTECTED,
                        reason="checked out in primary repository worktree",
                    )
                )
                continue
            if attached_wt.locked:
                branches.append(
                    BranchAuditEntry(
                        name=name,
                        head_sha=head_sha,
                        checked_out_at=checked_out_at,
                        classification=CLASS_PROTECTED,
                        reason="checked out in a locked worktree",
                    )
                )
                continue
            if attached_wt.classification == CLASS_DIRTY_OR_UNPROVEN:
                branches.append(
                    BranchAuditEntry(
                        name=name,
                        head_sha=head_sha,
                        checked_out_at=checked_out_at,
                        classification=CLASS_DIRTY_OR_UNPROVEN,
                        reason="checked out in a dirty or unproven worktree",
                    )
                )
                continue

        cls, reason, commits, files = _classify_commit(
            repo_root, base_sha, head_sha
        )
        branches.append(
            BranchAuditEntry(
                name=name,
                head_sha=head_sha,
                checked_out_at=checked_out_at,
                classification=cls,
                reason=reason,
                unique_commits=commits,
                touched_files=files,
            )
        )

    return tuple(worktrees), tuple(branches)


def audit_and_prune(
    repo_path: str | Path,
    *,
    base_ref: str = "origin/main",
    apply: bool = False,
    protected_branches: Iterable[str] = DEFAULT_PROTECTED_BRANCHES,
) -> AuditReport:
    """Audit all worktrees and local branches, optionally pruning provably landed/dead ones."""
    repo_root = _resolve_repo_root(Path(repo_path))
    base_sha = _resolve_ref_sha(repo_root, base_ref)
    protected = frozenset(protected_branches)

    worktrees, branches = _scan_repo(repo_root, base_ref, base_sha, protected)
    before = _count_entries(worktrees, branches)

    if not apply:
        return AuditReport(
            repo_root=str(repo_root),
            base_ref=base_ref,
            base_sha=base_sha,
            applied=False,
            before=before,
            after=before,
            worktrees=worktrees,
            branches=branches,
            actions=(),
        )

    actions: list[PruneAction] = []

    # 1. Prune missing worktree metadata first (no --force; only dead dirs).
    has_missing = any(
        w.can_prune and w.classification == CLASS_MISSING_WORKTREE
        for w in worktrees
    )
    if has_missing:
        proc = _run_git(repo_root, ["worktree", "prune"])
        actions.append(
            PruneAction(
                kind="worktree_prune",
                target=str(repo_root),
                classification=CLASS_MISSING_WORKTREE,
                ok=proc.returncode == 0,
                detail=proc.stderr.strip() or proc.stdout.strip() or "pruned",
            )
        )

    # 2. Remove provably landed, clean, unlocked secondary worktrees (never --force).
    for w in worktrees:
        if not w.can_prune or w.classification == CLASS_MISSING_WORKTREE:
            continue
        # Re-verify cleanliness right before removal.
        if _is_worktree_dirty(Path(w.path)) is not False:
            actions.append(
                PruneAction(
                    kind="worktree_remove",
                    target=w.path,
                    classification=w.classification,
                    ok=False,
                    detail="skipped: worktree no longer clean on re-check",
                )
            )
            continue
        proc = _run_git(repo_root, ["worktree", "remove", w.path])
        actions.append(
            PruneAction(
                kind="worktree_remove",
                target=w.path,
                classification=w.classification,
                ok=proc.returncode == 0,
                detail=proc.stderr.strip() or proc.stdout.strip() or "removed",
            )
        )

    # 3. Delete provably landed local branches.
    #    - LANDED_ANCESTOR uses safe `git branch -d`.
    #    - LANDED_PATCH_EQUIVALENT re-verifies `git cherry` has zero `+`
    #      commits before deleting.
    for b in branches:
        if not b.can_prune:
            continue
        if b.classification == CLASS_LANDED_ANCESTOR:
            proc = _run_git(repo_root, ["branch", "-d", b.name])
            actions.append(
                PruneAction(
                    kind="branch_delete",
                    target=b.name,
                    classification=b.classification,
                    ok=proc.returncode == 0,
                    detail=proc.stderr.strip()
                    or proc.stdout.strip()
                    or "deleted (-d)",
                )
            )
        elif b.classification == CLASS_LANDED_PATCH_EQUIVALENT:
            recheck = _git_cherry_unlanded(repo_root, base_sha, b.head_sha)
            if recheck is None or len(recheck) > 0:
                actions.append(
                    PruneAction(
                        kind="branch_delete",
                        target=b.name,
                        classification=b.classification,
                        ok=False,
                        detail="skipped: patch-equivalence re-check failed",
                    )
                )
                continue
            proc = _run_git(repo_root, ["branch", "-D", b.name])
            actions.append(
                PruneAction(
                    kind="branch_delete",
                    target=b.name,
                    classification=b.classification,
                    ok=proc.returncode == 0,
                    detail=proc.stderr.strip()
                    or proc.stdout.strip()
                    or "deleted (patch-equivalent verified)",
                )
            )

    post_wts, post_brs = _scan_repo(repo_root, base_ref, base_sha, protected)
    after = _count_entries(post_wts, post_brs)

    return AuditReport(
        repo_root=str(repo_root),
        base_ref=base_ref,
        base_sha=base_sha,
        applied=True,
        before=before,
        after=after,
        worktrees=worktrees,
        branches=branches,
        actions=tuple(actions),
    )


def format_markdown_report(report: AuditReport) -> str:
    """Render a human-readable Markdown report with before/after counts and unlanded items."""
    lines: list[str] = [
        "# Worktree & Branch Audit Report",
        "",
        f"- **Repository:** `{report.repo_root}`",
        f"- **Base ref:** `{report.base_ref}` (`{report.base_sha[:12]}`)",
        f"- **Mode:** `{'APPLY' if report.applied else 'DRY-RUN'}`",
        "",
        "## Counts (Before vs. After)",
        "",
        "| Metric | Before | After | Delta |",
        "| --- | ---: | ---: | ---: |",
        (
            f"| Worktrees | {report.before.worktrees_total} | "
            f"{report.after.worktrees_total} | "
            f"{report.after.worktrees_total - report.before.worktrees_total:+d} |"
        ),
        (
            f"| Local branches | {report.before.branches_total} | "
            f"{report.after.branches_total} | "
            f"{report.after.branches_total - report.before.branches_total:+d} |"
        ),
        "",
        "### Classification Breakdown (Before)",
        "",
        f"- **Worktrees:** {json.dumps(report.before.worktrees_by_class, sort_keys=True)}",
        f"- **Branches:** {json.dumps(report.before.branches_by_class, sort_keys=True)}",
        "",
    ]

    unique_branches = [
        b for b in report.branches if b.classification == CLASS_UNIQUE_UNLANDED
    ]
    unique_detached = [
        w
        for w in report.worktrees
        if w.classification == CLASS_UNIQUE_UNLANDED and w.branch is None
    ]

    lines.append("## Unique Unlanded Work (File Before Any Removal)")
    lines.append("")
    if not unique_branches and not unique_detached:
        lines.append("_None — zero unlanded branches or detached worktrees._")
        lines.append("")
    else:
        for b in unique_branches:
            loc = f" (checked out at `{b.checked_out_at}`)" if b.checked_out_at else ""
            lines.append(
                f"- **Branch `{b.name}`** (`{b.head_sha[:10]}`){loc} — "
                f"{len(b.unique_commits)} commit(s), {len(b.touched_files)} file(s):"
            )
            for c in b.unique_commits[:5]:
                lines.append(f"  - `{c.sha[:10]}` {c.subject}")
            if len(b.unique_commits) > 5:
                lines.append(
                    f"  - _...and {len(b.unique_commits) - 5} more commit(s)_"
                )
        for w in unique_detached:
            lines.append(
                f"- **Detached worktree `{w.path}`** (`{w.head_sha[:10]}`) — "
                f"{len(w.unique_commits)} commit(s), {len(w.touched_files)} file(s):"
            )
            for c in w.unique_commits[:5]:
                lines.append(f"  - `{c.sha[:10]}` {c.subject}")
        lines.append("")

    if report.actions:
        lines.append("## Prune Actions Executed")
        lines.append("")
        for a in report.actions:
            status = "OK" if a.ok else "SKIPPED/FAILED"
            lines.append(
                f"- `[{status}]` `{a.kind}` `{a.target}` ({a.classification}): {a.detail}"
            )
        lines.append("")

    return "\n".join(lines)


def _build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description=(
            "Audit git worktrees and local branches against a base ref and "
            "optionally prune provably landed/dead entries."
        )
    )
    p.add_argument(
        "--repo",
        default=".",
        help="Path to the git repository (default: current directory).",
    )
    p.add_argument(
        "--base-ref",
        default="origin/main",
        help="Git ref to audit against (default: origin/main).",
    )
    p.add_argument(
        "--apply",
        action="store_true",
        help="Actually prune provably landed/dead clean worktrees and branches (default: dry-run).",
    )
    p.add_argument(
        "--protect",
        action="append",
        default=[],
        help="Additional branch name(s) to protect from deletion (repeatable).",
    )
    p.add_argument(
        "--json",
        action="store_true",
        dest="as_json",
        help="Emit machine-readable JSON instead of Markdown.",
    )
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_arg_parser().parse_args(argv)
    protected = set(DEFAULT_PROTECTED_BRANCHES)
    protected.update(args.protect)
    try:
        report = audit_and_prune(
            args.repo,
            base_ref=args.base_ref,
            apply=args.apply,
            protected_branches=protected,
        )
    except AuditError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.as_json:
        print(json.dumps(report.to_dict(), indent=2, sort_keys=True))
    else:
        print(format_markdown_report(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
