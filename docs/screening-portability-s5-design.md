# Screening portability S5 — results collection: design note

Date: 2026-12-01. Slice: CPU #55 / screening-portability S5 (ex-CPU
#46/#50 gap lists). Audit: stewbert/screening-portability-audit-
2026-11-30.md, section F + blockers F1–F4. Base: 2f909f3 (S1 host
profile, S2 launcher adoption, S3 held-out distribution merged; S4
thermal/GPU abstraction built, merge pending — nothing here depends
on S4). This note is the design half; the code half is
`freetalon/screening/results_collection.py`,
`scripts/collect_results.py`, and
`tests/test_screening_s5_results_collection.py`.

## What S5 must solve (from the audit, verbatim shape)

- F1: all outputs are local-filesystem only; there is NO collection
  step — contrast run-suite-gate.sh, which scp-collects shard logs
  back to a per-run directory on seeker7 and aggregates. A node
  screening run's results would sit on the node until fetched by hand.
- F2: shared mutable state (one state DB, one runs/ tree per
  workspace); whose state wins on collection is undefined.
- F3: result filenames encode only task/head/run-index — no host
  identity; the same head on two hosts produces identically named
  records that overwrite on naive collection.
- F4: cross-check/anchor accounting reads the local runs tree — it
  must run where the run happened, or the runs tree must be collected
  with the results.

## Design

1. **Host-tagged run records (F3).** `enrich_run_record()` is the
   repo-side form of the audit's "add host_id to
   _heldout_common.write_run_record": a copy of the record carrying
   the producing host's `host_id` from the S1 ScreeningHostProfile.
   The absolute `worktree` path is reduced to its basename, so an
   enriched record embeds no host-absolute path. A record that
   already claims a different host_id than the profile's is refused
   at bundle build — misattributed evidence is worse than none.
2. **Manifest first, mirroring S3 and the suite gate.** Every bundle
   carries `results-manifest.json`: format version, host identity
   (`host_id` + the profile's Ollama model name — identity only,
   never a workspace/repo/held-out path), the screening head (or
   null), and a sorted per-file list (path, sha256, size, kind:
   `run-record` | `tally`). A bundle digest covers the canonical
   manifest, so any change to contents, host identity, or screening
   head changes the digest.
3. **What collects — and what never does.** Collectable files are
   run records (`*.json`) and tallies (`*.tally`) under the results
   directory. Runtime state is never collected: `worktrees/`,
   nested `results/`, `__pycache__/`, `*.pyc` are excluded and
   symlinks are refused outright. This is the F2 answer: collection
   moves evidence, not state — no state DB or runs/ tree is merged,
   so "whose state wins" never arises. Cross-check tooling runs
   against the collected evidence tree (F4); collecting the runs/
   tree itself remains, deliberately, not built.
4. **Verify-before-ingest at the collection point.** Verification
   runs before any file lands and rejects: altered manifest (digest
   mismatch), missing or extra members, per-file hash/size
   mismatch, link members, absolute or `..` member paths, members
   outside the `results/` prefix, and run records whose embedded
   host_id disagrees with the manifest. This — not the producing
   host's say-so — is how a fleet host's results return: any host
   can hand a bundle to any collection point, and the collection
   point trusts only the verified manifest.
5. **Collision-proof ingest layout.** Ingested files land at
   `<collection>/<host_id>/<relpath>`, so two hosts' identically
   named records coexist (F3 killed structurally, not by renaming
   files on the producing host). Re-ingesting identical bytes is
   idempotent; an existing file with different bytes is an error,
   never a silent overwrite.
6. **Aggregate, mirroring the suite gate.** `aggregate_collected()`
   sums score tallies over every ingested host tree, grouped by
   host and task. Duplicate (host, task, head, run_index) records
   are reported in a `duplicates` list and counted once — flagged,
   never silently double-counted.
7. **Determinism.** Bundles are byte-deterministic for identical
   inputs (sorted members, mtime 0, canonical enriched record
   serialisation), so two builds of the same results compare by
   digest alone.
8. **No seeker7 hardwiring, no GPU/Ollama assumption.** The bundle
   builder takes its host identity from whatever S1 profile the
   caller resolved; the CLI resolves it the same way the launchers
   do. Nothing contacts Ollama, a GPU, or a network, and no path in
   the manifest or bundle is absolute. Transport is deliberately
   unspecified, exactly as in S3: a single file plus its digest —
   scp over the fleet-control key, the signed-bundle publisher, or
   a manual copy all work.

## What this slice does NOT do (no prejudging)

- **S0 is untouched.** Collection works identically whether the
  model lived on the producing host or remotely; the manifest
  records the profile's model name as identity, not as a claim
  about where inference ran.
- No screening run, no LLM load, no launcher changes, and the live
  workspace `_heldout_common.py` is not edited: `enrich_run_record`
  is the seam its `write_run_record` adopts when the workspace
  launchers are next ported (S7 gate work), and bundle build already
  enriches records itself, so collection is correct before that
  adoption lands.
- No state-DB or runs/-tree collection (see point 3), and no new
  transport channel is invented.

## Remaining gaps (S6–S7, verbatim from the audit sketch)

- S6. critic.env completion (S, ~half day): default CRITIC_ENV
  resolution per host profile, ship/verify to .139 once reachable,
  batch drivers read flags via the seam not $WS/critic.env greps.
  Depends: S1, S2.
- S7. Fleet screening gate (M, 1–2 days): a run-screening-gate.sh
  analogue (ship, launch one batch on one host, monitor, collect,
  tally) + one proving batch at a known head compared against its
  seeker7 record. Depends: S1–S6. S7 is where S5's collect step and
  S3's distribution step are wired into one gate, and where the
  workspace `write_run_record` adopts `enrich_run_record`.

Within S5 itself, remaining gaps: no transport step (by design,
above), no runs/-tree collection for deep cross-check (F4 is served
for score/tally accounting; planner-attempt-level cross-check still
runs on the producing host), and no real screening results were
bundled in this slice — tests run against synthetic fixtures in the
exact `write_run_record` shape only.
