# Worktree & Branch Audit Tooling (PR #63)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/63
- **Branch:** `dev/ledger-worktree-branch-audit-2027-01-01` (off `main` `bdc5cf4`)
- **Tip:** `ec829d4ef5`
- **Board source:** `BOARD.md` §6 INTAKE (`2026-12-29`, *Worktree / branch audit on seeker7*)
- **Disjointness:** 100% additive (`scripts/worktree_branch_audit.py`, `tests/test_worktree_branch_audit.py`); zero file overlap with open PRs `#34`–`#62`.

## Summary
- **`scripts/worktree_branch_audit.py`** (pure Python stdlib, `INTAKE #21` layer-rule compliant):
  - Audits every local worktree and local branch against `--base-ref` (default `origin/main`) using verifiable git ancestry (`git merge-base --is-ancestor`) and patch-equivalence (`git cherry`).
  - Classifies entries into `PROTECTED`, `DIRTY_OR_UNPROVEN`, `MISSING_WORKTREE`, `LANDED_ANCESTOR`, `LANDED_PATCH_EQUIVALENT`, and `UNIQUE_UNLANDED`.
  - Dry-run by default; `--apply` prunes only provably landed/dead clean unlocked worktrees (`git worktree remove`, never `--force`) and provably landed branches (`git branch -d`, or re-verified `git cherry` zero-`+` deletion for rebased branches).
  - Emits before/after counts and a ready-to-file Markdown/JSON list of all `UNIQUE_UNLANDED` branches and detached worktrees (commit SHAs, subjects, touched file counts) so nothing carrying unique work is ever deleted without filing first.
- **`tests/test_worktree_branch_audit.py`**:
  - 6 hermetic `unittest` cases using isolated temporary git repos (`GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=/dev/null` for clean-room parity).

## Verification (Local Standing Bar)
- `python3 -W error -m unittest tests.test_worktree_branch_audit -v`: **6/6 PASS × 5 consecutive runs** (`~2.15s/run`), plus PEP 420 namespace-package import verified without `scripts/__init__.py`.
- `ast.parse` + secrets hygiene scan: **CLEAN**.
- Hosted GitHub Actions `Tests` CI is advisory only per house rules; local standing bar is authoritative.

---

## Keeper review — 2027-01-01 10:54 PT — ACCEPTED

PR #63 (dev/ledger-worktree-branch-audit-2027-01-01 @ ec829d4ef5359abe4b67f32b95df7fca73229cfb): scoped verification PASS at the exact tip — tests.test_worktree_branch_audit 6/6 OK rc=0 (real suite, detached clone; log stewbert/tracking/pr-review-62-63-2027-01-01.log on seeker7). ACCEPTED pending train; train position 38, behind #62.
