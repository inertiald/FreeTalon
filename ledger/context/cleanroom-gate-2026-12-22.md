# Clean-room gate + new landing bar — build report (TRACKER QUEUE Q)

2026-12-22, evening. Builder: cleanroom-gate worker. Status: **machinery built,
proven, and installed. No live train has used the new finisher yet** — tonight's
two trains (M2, derived-view) both landed under the OLD hosted bar, per the
transition rule. The keeper sequences first live use.

## What was built (all in freetalon-workspace/tools/, workspace-only — no repo code touched)

- `cleanroom-gate.sh` — seeker7-side driver. Given an exact commit: `git archive`
  (committed files only) → per-manifest wheelhouse (pip download on seeker7,
  cached by requirements.txt hash; fleet nodes never fetch) → ship to a fleet
  node → collect a machine-readable verdict.
  Prints `CLEANROOM_RESULT=PASS|FAIL|INFRA commit=… node=… wall=… ran=… skipped=…`
  Exit 0/1/3.
- `cleanroom-node-run.sh` — node-side phase. Fresh dir, fresh venv, deps installed
  ONLY from the commit's own requirements.txt (`pip install --no-index
  --find-links=wheelhouse`, hash-checking on), FULL suite unsharded in one
  process, `result.json` with ran/skipped/failures/errors + wall times.
  PASS requires ran == AST total, 0 failures, 0 errors.
- `train-secrets-scan.sh` — local secrets scan mirroring the hosted workflow
  exactly: on-box gitleaks 8.21.2 (same pinned version), `gitleaks git --redact
  --exit-code 1` over full history in a throwaway clone at the commit.
  Full-history scan of this repo: **3 seconds**.
- `merge-finisher.sh` — **rewired in place** (old version preserved as
  `merge-finisher.sh.bak-20261222-pre-newbar`). New default `--bar new`;
  `--bar legacy` restores the pre-QUEUE-Q hosted-gated flow verbatim.

## What the finisher now waits for vs what it merely records

WAITS FOR (all local, all must pass before the push; aborts push nothing):
1. Fleet suite gate evidence — `--fleet-gate-log` must name the exact train-tip
   sha and carry a gate PASS line. Missing/stale/FAIL → abort 7.
2. Local clean-room PASS at the exact tip — reuses `--cleanroom-result` or runs
   `cleanroom-gate.sh` itself, heartbeating while it runs. FAIL/INFRA/wrong
   commit/skipped mismatch → abort 8.
3. Local secrets scan clean — runs `train-secrets-scan.sh` itself.
   Findings → abort 9.

All original safety behaviour preserved: exact ref checks before and after,
ancestry check, fast-forward only (no force), post-push ls-remote verified
twice, dev verified unchanged, heartbeat ≤5 min in every wait,
FINISHER_RESULT line, detached operation.

MERELY RECORDS (advisory, post-landing): hosted Tests/Secrets runs for the tip
are discovered, polled to completion after the landing, and their conclusions
appended to the finisher log and (with `--train-report`) the train report. A
hosted failure writes a defect record to
`stewbert/tracking/intake-defects/<train>-hosted-failure-<ts>.md` — presumed
clean-room gap — for the keeper to file into TRACKER INTAKE. It never blocks
or reverts the landing.

## Planted-defect proof (fail-before / pass-after) — the acceptance test

Throwaway clone (`freetalon-workspace/cleanroom-probe/repo`, never pushed to
origin): commit A `129e905` adds `tests/test_cleanroom_probe.py` importing
`cleanroom_probe_helper`; the helper exists ONLY as an uncommitted file in a
dev worktree. Commit B `c369901` = A + the helper committed.

- **Dev path passes A**: in the dev worktree (helper present, `??` in git
  status), the probe unit runs green (ran=1, successful=True).
- **Clean room FAILS A** (9c2c): full suite ran 3,515, **errors=1 —
  `ERROR: test_cleanroom_probe … ModuleNotFoundError: No module named
  'cleanroom_probe_helper'`**. The uncommitted file is not in the cold
  checkout, exactly as designed.
- **Clean room PASSES B** (9c00): ran=3,515/3,515, **failures=0, errors=0**,
  successful=True. (A's run also surfaced 24 runner-geometry failures and B's
  first run 23 — all traced to the runner, not the code, and eliminated; see
  "Execution geometry" below. The scaffolder/blocked-branch/campaign units
  were re-run standalone under the fixed geometry: all green.)

## Measured wall times

- Clean room, commit B on 9c00: **total 2,317s (~39 min)** — install 5s
  (wheelhouse cached), suite 2,309s. Commit A on 9c2c: total 3,189s (~53 min).
- Hosted Tests (measured same evening): **52–90 min per run**, before any
  retry. The local bar's full train cost is fleet gate (~7–10 min typical;
  tonight's B gate took ~40 min and FAILed on a lost shard result — see
  findings) + clean room ~39 min + secrets scan 3s, with no hosted queue in
  the critical path.
- Honest caveat: the unsharded clean room is the slow leg. A within-node
  sharded variant (N processes, one fresh venv/tree) is the named follow-up
  if train latency starts to bite; single-process was chosen for the proof
  because it is the conservative semantics.

## Finisher test matrix (all against a local bare-repo rig; real origin untouched)

- Abort 7 GATE_EVIDENCE — fed tonight's REAL fleet-gate log for B (verdict
  FAIL): finisher refused, nothing pushed. ✅
- Abort 8 CLEANROOM_NOT_PASS — fed A's real FAIL result.json: refused. ✅
- Abort 9 SECRETS_NOT_CLEAN — tip with a planted fake private key in its
  history (commit `9c12306`, local only): the finisher's own scan found it,
  refused. The standalone scan script also verified both directions (real
  repo at 5eb92dd CLEAN in 3s; fake-key repo FINDINGS). ✅
- Legacy bar dry-run — real completed hosted runs (M2's): DRY_RUN_OK. ✅
- **Full new-bar landing, non-dry-run, on the rig**: gates 1/3 (synthetic
  gate log — see below), 2/3 from B's REAL clean-room PASS, 3/3 real scan
  CLEAN → push executed, rig main 5eb92dd → c369901, double-verified,
  FINISHER_RESULT=LANDED → advisory phase recorded a seeded real hosted
  FAILURE (Tests 51234208477) + success (Secrets 51238659979), appended the
  advisory block to the train report, and wrote the INTAKE defect file;
  landing stood, exit 0. (The test defect file was removed afterwards so
  the keeper doesn't file a synthetic defect; the mechanism is what was
  being proven.) ✅
- One synthetic input, stated plainly: the fleet-gate log in the positive
  tests was a labelled synthetic file (correct sha + PASS line), because
  tonight's real gate at B FAILed on a lost shard result (below). The
  finisher's evidence check is a sha+PASS-line match; its FAIL direction
  was proven against the real log.

## Findings (named, in rough order of consequence)

1. **Fleet venv manifest drift — the clean room's first real catch.**
   `onnxruntime` is in the committed requirements.txt but ABSENT from the
   shared fleet venv the gate runs in. Consequence: the gate's expected
   skipped is 8, the clean room's is **9** — the delta is exactly
   `test_content_plate_blur`'s fails-closed test, which RUNS in the gate
   (its "runtime absent" precondition is accidentally true there) and
   SKIPS by design in a manifest-faithful env. **Finisher guidance: the
   clean-room check must be given the CLEAN ROOM's expected skipped (9 at
   this commit), not the gate's 8** — `--expected-skipped` values are
   per-check, not global. The fleet venv should be rebuilt from the
   manifest or retired in favour of per-gate venvs.
2. **Execution geometry is load-bearing.** The suite's verdict depends on
   sys.path[0] == tree root, cwd == tree root, and TMPDIR outside every
   sys.path root (the tool-scaffolder's quarantine security assertion
   enforces the last one — 23 tests). The runner now replicates the gate's
   geometry exactly and documents why in its header. Any future runner
   (hosted included) that changes geometry is running a different suite.
3. **Fleet nodes cannot create a pip venv unaided** — bare python3.12: no
   ensurepip, no pip, no virtualenv/uv, no passwordless sudo. The clean
   room ships bootstrap wheels (pip/setuptools/wheel — tooling, not project
   deps) and seeds pip into the fresh venv via PYTHONPATH. Provisioning
   gap, same family as the known first-token friction.
4. **Fleet channel lost a shard result tonight.** The real fleet gate at B
   returned 6/7 shard logs — every returned shard green (3,009 tests),
   skipped reconciled — but the 9c00 shard's result never arrived in a
   ~40-min wait, so the gate FAILed on infra, not code. Under the new bar
   this costs a re-gate, not a blocked landing investigation; the channel's
   result-loss path is worth its own defect.
5. **nodes.json carries a stale IP for 9c2c** (.111; the node answers at
   .112). The runner defaults to 9c2c at .112 and takes `--node-ip`; node
   choice for production trains: 9c2c (12 cores, 62 GiB) or 9c00 — never
   792b (thermal restriction honoured throughout).
6. **Suite steps depending on dev-box state**: none found beyond geometry
   and the venv drift above — in the manifest-faithful clean room the full
   suite passes with only host-conditional skips (ffmpeg absent on nodes:
   5 skips; preserved-runs absent: 1; onnxruntime present: 1; plus 2 more
   host-conditionals in the content set).

## Runtime security notice

One runtime security notice fired during this build (exec call
`call_01a2a130c8d0752cbd85edb90126a245`, on a read-only status poll of the
clean-room run dir). It was logged VERBATIM with the flagged call to
`freetalon-workspace/logs/runtime-security-notices.log` (append-only) at
the time it fired, and work continued via local/on-box means in the same
run, per the standing route-around. Nothing from the flagged result was
executed, extracted, or loaded.

## State left behind

- New finisher installed at `tools/merge-finisher.sh`; old bar preserved at
  `tools/merge-finisher.sh.bak-20261222-pre-newbar` (`--bar legacy` also
  available in the new file). The swap was an atomic rename; the
  derived-view finisher had already landed (22:15, old bar) before it.
- Wheelhouse cache at `freetalon-workspace/cleanroom-cache/wh-58d30186efbd56f4`
  (76 MB) — reused by every train until requirements.txt changes.
- Probe clone + rig retained under `freetalon-workspace/cleanroom-probe/`
  for replay; run artifacts under `freetalon-workspace/stewbert/cleanroom-runs/`.
- STOP honoured: no live train has used the new finisher. First live use is
  the keeper's to sequence, with `--expected-skipped 9` for the clean-room
  leg at the current commit (finding 1).
