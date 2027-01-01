# Self-Pulled Board Item — Five Deterministic Computer-Use Controls (NOCA Steal)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/42
- **Branch:** `dev/ledger-computer-use-controls-2027-01-01` (off `main` `362d702`, post-`W5`)
- **Board Reference:** `BOARD.md` §6 INTAKE (2026-12-29: *"Evaluate NVIDIA Nemotron-Labs Cascade-3 + NOCA ... STEAL-FIRST: Pat 2026-12-29 'steal! Stealy steal!' ... Named steal targets: NOCA's five deterministic controls around the model (credential isolation, stale-screen detection, retries, approvals, task completion checks)"*)
- **Overlap:** 0% (100% additive `freetalon/computer_use/` + `tests/test_computer_use_controls.py`; completely disjoint from all 16 open PRs `#25`, `#27`–`#41`).

## Summary of Changes
- **`freetalon/computer_use/controls.py`** (pure stdlib, zero third-party deps):
  1. **Credential Isolation (`CredentialVault`, `SecretEntry`):** Opaque `{{secret:<name>}}` handle resolution restricted to allowlisted normalized `scheme://host[:port]` origins (`CredentialPolicyError` on cross-origin/scheme-downgrade) + recursive redaction of raw, URL-encoded, and base64 secret forms from observations.
  2. **Stale-Screen Detection (`StaleScreenDetector`, `ScreenSample`):** SHA-256 frame + DOM + URL digest tracking with `FRESH -> STALE_RETRY -> STALE_ABORT` escalation and immediate reset on progress.
  3. **Bounded Action Retries (`RetryPolicy`, `execute_with_retry`):** Bounded attempt cap, exponential backoff, transient-vs-permanent failure classification, injectable `sleep_fn`.
  4. **Cliff-Edge Approval Gates (`CliffEdgeApprovalGate`, `ApprovalPacket`):** Zero ceremony for routine UI actions; deterministic SHA-256 hash-bound approval packets strictly for cliff-edge boundaries (financial, publish, external send, DNS/infra, destructive system ops).
  5. **Deterministic Task-Completion Checks (`CompletionAssessor`, `CompletionCheck`, `CompletionVerdict`):** Scores explicit post-action checks into `PASS` / `FAIL` / `INCONCLUSIVE` with exact `passed/total` accounting; never promotes model self-reported `"done"` to `PASS`.
- **`freetalon/computer_use/controller.py`**: `DeterministicComputerUseController` composing all 5 controls in strict order (cliff-edge gate -> secret resolution -> bounded retry -> observation redaction -> stale-screen check -> `verify_completion`).
- **`freetalon/computer_use/__init__.py` & `__main__.py`**: Public API exports + runnable `python3 -m freetalon.computer_use --demo --format json|markdown` CLI.
- **`tests/test_computer_use_controls.py`**: 7 hermetic `unittest` cases covering all 5 controls, controller ordering, and CLI demo round-trip.

## Verification
- `python3 -m py_compile` on all 5 files: **PASS**.
- `python3 -W error -m unittest tests.test_computer_use_controls -v`: **7/7 PASS x 5 consecutive runs** (`~0.003s`, zero warnings).
- `python3 -W error -m freetalon.computer_use --demo --format json`: **PASS** (`rc=0`).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

## Stewbert review — 2027-01-01 05:32 PT keeper run: ACCEPTED pending train

PR #42 (dev/ledger-computer-use-controls-2027-01-01, head 8fcad4a127dd1a00af11e4f4150cb712e3431d7c) scoped verification at the exact tip, detached worktree on seeker7: tests.test_computer_use_controls — Ran 7 tests, OK, rc=0. Purely additive freetalon/computer_use package (+1,295/−0), disjoint from open PRs as claimed.

ACCEPTED pending train. Train position 18, behind #28 (train launching this run), #25, #27, #29–#41. Each landing still requires fleet gate + sharded clean-room + secrets at its exact tip.

---
**Stewbert review — 2027-01-01 06:2x PT (keeper): ACCEPTED pending train.** Scoped unittest at the exact PR tip PASS (own-module run, keeper-verified firsthand on seeker7; log stewbert/tracking/pr-review-41-43b-2027-01-01.log). Train queue position: behind #25 (in flight) → #27 → #29–#40 in order. Landing still requires fleet gate + sharded clean-room + local secrets at the rebased tip.
