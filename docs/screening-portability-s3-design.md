# Screening portability S3 — held-out distribution: design note

Date: 2026-12-01. Slice: CPU #50 / TRACKER BACKLOG #60 (ex-CPU #46 gaps).
Audit: stewbert/screening-portability-audit-2026-11-30.md, section S3 +
blockers D1–D3. Base: e44d8af. This note is the design half; the code
half is `freetalon/screening/heldout_distribution.py`,
`scripts/ship_heldout.py`, and
`tests/test_screening_s3_heldout_distribution.py`.

## What S3 must solve (from the audit, verbatim shape)

- D1: the held-out set exists ONLY on seeker7 (`tools/heldout/`); no
  shipping mechanism exists (contrast: run-suite-gate.sh ships a git
  archive + manifest).
- D2: distributing the set means copying the hidden tests onto the
  machine under test's fleet peers, with no checksum/manifest or
  access-control story. "That is a methodological decision, not just
  plumbing."
- D3: worktree creation clones from a LOCAL repo path and checks out a
  pinned head; nothing guarantees the pinned head is present/fetchable
  on the screening host.

## Design

1. **Manifest first, mirroring the suite gate.** Every bundle carries
   `heldout-manifest.json`: format version, placement mode, pinned
   head (or null), and a sorted per-file list (path, sha256, size,
   tier). A bundle digest covers the canonical manifest, so any change
   to contents, placement, or pinned head changes the digest.
2. **Tiers.** `secret` = `tests_a/`, `tests_b/`, `tests_c/`, plus
   `score.py` (the scorer resolves/runs the hidden tests, so it ships
   with them; an exam-only bundle cannot self-score). Everything else
   distributable is `public`. Runtime state is never distributed:
   `worktrees/`, `results/`, `__pycache__/`, `*.pyc` are excluded, and
   symlinks in the source tree are refused outright.
3. **Hidden-test placement is an explicit ship-time choice, NOT a
   decision this slice makes.** Default placement is `exam-only`
   (hidden tests + scorer stay on seeker7; the receiving host runs
   exams and scoring happens centrally after S5 collection).
   `full` placement ships the tests and is available only via the
   explicit `--include-hidden-tests` flag; the placement is recorded
   in the manifest, and verification of an exam-only bundle FAILS if
   any secret-tier file is present. If shipping full bundles to fleet
   peers changes held-out hygiene, that remains Pat's methods call
   per the audit — this code makes the choice visible and auditable
   instead of burying it in an scp command.
4. **Integrity on receipt.** Verification runs before extraction and
   rejects: altered manifest (digest mismatch), missing or extra
   members, per-file hash/size mismatch, link members, absolute or
   `..` member paths, and members outside the `heldout/` prefix.
   Extraction never writes outside its destination.
5. **Pinned-head availability (D3).** `check-head` / 
   `check_pinned_head()` proves the target repo already holds the
   pinned screening commit (`git rev-parse --verify <head>^{commit}`)
   before a bundle stamped with that head is shipped there. It does
   not fetch: how the head arrives (bundle publish, git fetch) is the
   existing fleet machinery's job, not S3's.
6. **Determinism.** Bundles are byte-deterministic for identical
   inputs (sorted members, mtime 0), so two builds of the same set
   compare by digest alone.
7. **Transport is deliberately unspecified.** The bundle is a single
   file plus its digest; scp over the fleet-control key (the
   ship-critic-env.sh pattern), the signed-bundle publisher, or a
   manual copy all work. S3 does not invent a new channel.

## What this slice does NOT do (no prejudging)

- **S0 is untouched.** Nothing here assumes a GPU node or a remote
  Ollama; the bundle is host-agnostic and the S1 host profile still
  owns Ollama URL/model resolution.
- No screening run, no LLM load, no launcher changes, no change to
  `tools/heldout/` on seeker7, no node was shipped anything.
- Access control beyond placement + integrity (e.g. encrypting a
  full bundle at rest on the receiver) is NOT built: with exam-only
  as the default there is nothing secret at rest to encrypt, and an
  encryption story for `full` bundles should be designed with the
  methods decision, not before it.

## Remaining gaps (S4–S7, verbatim from the audit sketch)

- S4. Thermal/GPU abstraction (M, 1-2 days; only meaningful under S0a):
  collapse the four monitors into one policy file (thresholds as data),
  probe seam returns "no GPU" as a first-class state, fan seam gains a
  node implementation or an explicit waived-discipline flag in the run
  record. Under S0b this slice instead re-points probes at the model host.
  Depends: S0, S1.
- S5. Results collection (M, 1 day): host-tagged run records (add host_id
  to _heldout_common.write_run_record), per-run state DB / runs dir under
  the run's own directory (kills F2 sharing), scp collect + aggregate step
  mirroring the suite gate, cross-check runnable against collected trees.
  Depends: S1, S2.
- S6. critic.env completion (S, ~half day): default CRITIC_ENV resolution
  per host profile, ship/verify to .139 once reachable, batch drivers read
  flags via the seam not $WS/critic.env greps. Depends: S1, S2.
- S7. Fleet screening gate (M, 1-2 days): a run-screening-gate.sh analogue
  (ship, launch one batch on one host, monitor, collect, tally) + one
  proving batch at a known head compared against its seeker7 record.
  Depends: S1-S6.

Within S3 itself, remaining gaps: no transport/collection step (by
design, above), no encryption for `full` bundles, no launcher wiring
that consumes a bundle automatically (that is S7's gate), and the
real held-out set was only inventoried read-only in tests against
synthetic fixtures — a first real build/verify of the live set is a
safe follow-on (build + verify only, no ship).
