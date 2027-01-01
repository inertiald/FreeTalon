# QUEUE V Slice B — FAILOVER + SHEDDING — design + scoping pass

Date: 2026-12-28 (PT). Slice type: DESIGN + SCOPING ONLY. No product
code was built, no job was killed, no PDU cycle was run in this slice.
Grounding: `freetalon/orchestrator/fleet_jobs.py` read in full at
origin/main **085fa60** (1,590 lines); the standalone operator mirrors
read in full on seeker7 — `freetalon-workspace/tools/fleet-job-runner.py`
(1,122 lines), `freetalon-workspace/tools/fleet-jobs-server.py`
(612 lines), `freetalon-workspace/tools/fleet-jobs-dispatch.py`
(770 lines); the Slice A prior-art brief
(`stewbert/tracking/queue-v-slice-a-prior-art-2026-12-27.md`, 32,900 B)
and the slice-6 train report
(`stewbert/tracking/queue-v-slice-a-lease-train-2026-12-28.md`,
8,710 B, footer verified in prior keeper runs). QUEUE V text is
TRACKER.md QUEUE item V (2026-12-26 21:58 PT).

Vocabulary used honestly throughout: this channel has **no checkpoint
and no live migration**. A "migrated" job is a job *restarted from
scratch* on another node (fresh fetch of spec + inputs.tar.gz, argv
rerun from the beginning, `FLEET_JOB_ATTEMPT` incremented). Partial
stdout/outputs on the losing node are lost unless the job itself made
them durable elsewhere. Every mechanism below is restart, never
resume. Any design that implies otherwise is a lie about argv jobs.

---

## 1. What Slice A landed that Slice B builds on (verified in code)

All at origin/main 085fa60; repo contract in `fleet_jobs.py`, mirrored
inline in the three standalone tools (they cannot import the package;
the tests pin the repo form — this triple-mirror cost applies to every
Slice B slice and is priced into the estimates).

1. **Claim lease + fencing + retryable requeue (slice 6, 2d69ce0).**
   `LEASE_DURATION_S = 180.0`, `MAX_ATTEMPTS = 3`.
   `claim_record()` stamps claimed.json {node, claimed_at, attempt,
   lease_expires_at} on the SERVER clock (fleet clocks are unsynced;
   no lease arithmetic reads a node clock). `heartbeat_extension()`,
   `lease_deadline()` / `lease_expired()`, `sweep_decision()` —
   expired + retryable + attempts left → `requeue`; expired +
   non-retryable or attempts exhausted → `lost`, by name.
   `attempt_accepted()` / `stale_attempt_error()` fence result posts:
   a superseded attempt is rejected `409 STALE-ATTEMPT job=…
   attempt=… superseded by attempt=…`. A post with NO attempt header
   (pre-slice-6 runner) is still accepted — rollout leniency Slice B
   must not silently widen.
2. **The sweeper exists but is lazy.** `FleetJobsDispatcher.sweep_one()`
   / `sweep_expired()` (fleet_jobs.py:1242/1302) and the CLI twin in
   fleet-jobs-dispatch.py:523 act ONLY when someone reads state:
   `job_state()` calls `sweep_one()` ("reading state IS the sweep"),
   and `wait()` polls `job_state()`. **The server has no sweep code
   and no background thread at all** (grep: zero sweep references in
   fleet-jobs-server.py). If nobody waits on a run, an expired lease
   sits in claimed/ forever. Failover today is a property of having a
   waiter, not of the channel.
3. **Runner heartbeat.** fleet-job-runner.py `_telemetry_loop()`:
   every `TELEM_S` (30 s, = lease/6) it heartbeats every job in
   `_ATTEMPTS`. A 409 heartbeat is logged as fencing working, not
   retried. Detection floor for a dead runner is therefore: last
   successful heartbeat + 180 s lease, then the next state read.
4. **Live proof already on record for the pool/retryable case**
   (slice-6 train report §live proof): runner SIGKILLed mid-run on
   freetalon-77fa → job requeued → reclaimed attempt 2 on
   freetalon-ccb0 → `done exit=0 attempt=2`; fence run on ccb0→9e06
   with forged attempt-1 result/heartbeat/fail each rejected 409;
   non-retryable job → `lost` at expiry. Direction (1) is therefore
   PROVEN for pool jobs with an active waiter. It is not proven —
   and in two cases not possible — for the cases in §2.
5. **Admission / temperature machinery (slices 1–3, 5b, temp-ceiling).**
   Telemetry carries {temp_c, running, slots_used, slots_total,
   draining} (`telemetry_signal()`, TELEMETRY_SIGNAL_FIELDS); the
   runner samples package temp at 1 s (`_temp_sampler_loop`,
   `TempPauseTracker`: pause after ≥3 consecutive ≥ceiling samples
   spanning ≥10 s, ceiling 85 °C, hysteresis 5 °C, package-sensor
   only). **The pause stops NEW admissions only. Nothing ever acts
   on a job already running when the node heats up.**
   `draining` in telemetry is the slice-3 exclusive-job admission
   drain (`drain_due()`, oldest exclusive offer waiting ≥120 s) —
   it is NOT a node drain and must not be reused as one by name.
6. **Pool addressing + spill (slice 4).** Pool jobs (`node: null`)
   are claimable by any node whose census policy allows their class
   (`pool_eligible()` / `policy_allows_class()`); spill is a hot or
   full node simply not claiming. Census (live, read this run):
   firm = 306e, 77fa, 8abf, 9c42, 9e06, ccb0, cdb1; spare-only =
   9c00, 9c2c; none = 792b; every ceiling 85 °C.
7. **Spare yield (QUEUE O slice 1, pre-Slice-A).** `spare_yield_due()`:
   a running spare job whose node load/core is ≥ its declared ceiling
   for 2 consecutive samples is SIGKILLed by its own runner, which
   posts a normal result with `yielded: true`, exit_code null,
   state done. **Nothing downstream consumes `yielded`** (grep: no
   occurrence in server, dispatch CLI, or fleet_jobs.py). A yield
   today TERMINATES the run with a receipt. It is a kill, not a shed.
8. **Runner shutdown shape.** On SIGTERM the runner stops claiming
   and waits for running jobs to finish (graceful drain of itself);
   job children are started `start_new_session=True`, so a SIGKILLed
   runner leaves its job processes ORPHANED and still running on the
   node — they just stop heartbeating. This matters for test design
   in §5: "kill the runner" and "the job died" are different events.

## 2. The gaps, named (grep-verified this run)

- **G1 — No active sweeper.** No server-side or daemon sweep; expiry
  is discovered only by a polling waiter/dispatcher (see §1.2).
  Directions (1) and (2) both inherit unbounded detection latency
  whenever a run has no live `wait()`.
- **G2 — Addressed jobs cannot re-route.** `sweep_one()` returns an
  expired job to pending/ unchanged, and `pending_offers()` /
  server `_offers()` offer an addressed job ONLY to its named node
  (pool jobs are the only re-placeable kind). An addressed job whose
  node dies is requeued to wait for the dead node, forever, until
  attempts… never advance, because nobody can claim it. Direction
  (2) is IMPOSSIBLE today for addressed jobs — the majority shape.
- **G3 — No voluntary-shed signal path.** Grep for
  shed|vacate|release|preempt|migrat across runner, server, dispatch
  CLI and fleet_jobs.py: zero hits in the channel machinery. The
  server's complete endpoint list is /health, /seen, /fleet,
  /offers, /list, /fetch, /telemetry, /claim, /heartbeat, /result,
  /fail. There is no way for a runner to say "take this job back",
  and no way for an operator to say "drain this node".
- **G4 — No node-down signal distinct from per-job lease expiry.**
  `seen.json` + `healthy_nodes(max_age_s=120)` exist in the
  dispatcher/CLI, and the server maintains seen on every poll/post,
  but nothing feeds node staleness into the sweep: a dead node's
  jobs each wait out their own full lease, and a node that is down
  is indistinguishable in the sweep from a single partitioned runner.
  (Nomad separates these: node heartbeat TTL → node down → allocs
  lost/rescheduled. We have the raw material, unwired.)
- **G5 — Thermal/pressure acts on admission only.** The sustained-
  excursion pause (§1.5) never sheds a RUNNING job; memory pressure
  likewise: slice 5b's scope OOM-kill maps to a terminal
  `memory_max_exceeded` failure, not a requeue. Direction (3) has
  no trigger wired to any running job.
- **G6 — Spare yield is terminal.** §1.7: a yielded spare job is
  done, not requeued, even when it declared `retryable: true`.
  The one shed-like event the channel already produces loses the run.
- **G7 — No shed/drain event record.** lease.json records requeues
  from expiry; there is no named record (reason, source node, trigger)
  for a voluntary shed or a node-down reroute, so a future live test
  could not prove WHY a job moved. Fencing gives us the attempt
  trail; the cause trail is missing.

Note on the QUEUE V text vs the census: it names 792b + 9c2c as
"natural shed-test subjects". 792b's census policy is **none — it
can never claim a job**, so it cannot hold a running job to shed;
and cooking either node to a real thermal trigger is explicitly
forbidden ("do not cook them"). §5 resolves this: 9c2c participates
only with a SIMULATED shed signal at idle-class load; 792b is a
telemetry-only subject. Real-heat shed proof happens on a firm node
with a lowered test ceiling. The queue text's premise is corrected
here, not silently obeyed.

## 3. Prior art, read for this slice

Method note: this pass read Nomad's official drain and heartbeat
documentation and drainer design write-up via web search results,
and re-used the Slice A brief's in-code HTCondor/Graphile reads
(cited there: `src/condor_startd.V6/claim.cpp` lease/alive timers,
execution-point config manual; Graphile `getJobs.ts` +
force-unlock docs). One follow-up search in this pass was rate-
limited by the search service and was NOT retried; no claim below
rests on it.

### 3.1 Nomad — drain, heartbeat TTL, disconnect (the primary model)

- **Drain = eligibility off FIRST, then migrate, with a deadline.**
  `nomad node drain -enable` marks the node ineligible for new
  placements, migrates service allocations per their `migrate`
  stanza (max_parallel, health-gated), lets batch allocations run
  to completion or the deadline, and force-removes whatever is left
  AT the deadline (default 1 h; `-force` = immediately). TAKE:
  the three-phase shape — (a) stop new claims, (b) move what can
  move / let the rest finish, (c) a named deadline after which the
  remainder is shed by force. This maps exactly onto our retryable
  vs non-retryable split: retryable = migrate (restart elsewhere),
  non-retryable = batch semantics (finish in place or be lost at
  the deadline, by name). REJECT: migrate health-gating and
  max_parallel rolling (no health checks exist for argv jobs; at
  10 nodes, parallel shed of ≤ slots jobs is bounded already), and
  the separate eligibility command as a second verb — one drain
  record carrying both flags is enough at our scale.
- **Node failure is a HEARTBEAT verdict, not a per-job one.**
  Clients heartbeat; missing the TTL + `heartbeat_grace` marks the
  NODE down and its allocations lost/disconnected and rescheduled.
  Nomad's own docs name the tradeoff: longer TTL = slower
  replacement, shorter TTL = false downs from transient partitions.
  TAKE: a node-down declaration derived from seen.json staleness
  (our 120 s healthy window already exists) as a DISTINCT input
  that (i) accelerates rerouting eligibility for that node's jobs
  and (ii) is recorded as the cause — while the per-job 180 s lease
  remains the actual fuse, so a partitioned-but-alive runner is
  still fenced, never double-run. REJECT: Nomad's disconnect block
  (`lost_after`, `replace=false`, reconcile keep-original /
  keep-replacement / best-score) — reconciliation policy for
  long-lived services is ceremony for batch argv jobs whose
  replacement either completed (fencing already decides) or didn't.
- **Reschedule is bounded and declared per job.** Nomad allocs
  reschedule per the job's reschedule stanza; exhausted attempts
  stay failed, visibly. Already our shape: `retryable` declaration
  + MAX_ATTEMPTS=3. No change; cited so Slice B does not invent a
  second retry policy.

### 3.2 HTCondor — vacate (the shed model), from the Slice A in-code read

- The startd can VACATE a claim: the job is killed on the node and
  returns to the schedd queue to be matched again. Without a
  checkpoint, vacate = rerun from the start; HTCondor is explicit
  that this is the semantics, and jobs opt into checkpointing
  separately. TAKE: (a) the vacate verb itself — node-initiated,
  server-mediated, job returns to pending with its identity and
  attempt history intact; (b) the honesty: our shed is vacate-
  without-checkpoint, and the design says so wherever it says
  "migrate". The Slice A code already records the boundary in
  `spec_retryable()`'s docstring: "our argv jobs are not generally
  idempotent, so HTCondor's rerun-on-vacate does not transfer" —
  unexamined. Slice B's resolution: vacate transfers ONLY for jobs
  that declared `retryable: true`, which is precisely the job's own
  idempotence declaration. Non-retryable jobs are never vacated;
  they finish or are lost, by name. REJECT: ClassAd requirement/
  rank expressions for the shed decision (the runner's local
  signals — package temp, MemAvailable — are the machine's say,
  in Python, per Slice A §2.3), and periodic checkpointing
  (no argv job in this channel can checkpoint; out of scope).

### 3.3 Graphile Worker — force-unlock (the operator lever)

- Graphile's `force_unlock_workers` exists for when an external
  system KNOWS the worker is dead, bypassing the 4 h lock.
  Slice A already named our equivalent: the keeper's node
  death-watch (rule 18, PDU authority). TAKE, narrowed: when the
  keeper/operator has positive knowledge a node is down (PDU cycle
  issued, node dark across two probes), a reroute may be authorised
  BEFORE lease expiry — but fencing (attempt+1) is what makes that
  safe, and the early reroute must be recorded as force-unlocked
  with its evidence. This is an optimisation on G4, not the base
  mechanism; it is scoped last (§4, B4) so the base path is proven
  at lease speed first.

### 3.4 Dask work stealing — rejected again, for the record

Stealing moves UNSTARTED tasks; a running argv process cannot be
stolen, and our runner claims only what it is about to run
(Slice A §2.4 rejected prefetch for the same reason). There is no
stealable state in this channel. Not scoped.

## 4. The design, per direction, as scoped build slices

Conventions for every slice: repo contract first in
`freetalon/orchestrator/fleet_jobs.py` + tests, then the inline
mirrors in server / runner / dispatch CLI, cross-checked the way
slices 3/5b/6 did (randomised repo↔mirror case runs). Estimates are
new lines including tests, across all four files. Every slice ends
with a fleet gate at its tip and STOPs before its merge train,
per standing practice.

### Direction (1) — job dies mid-run → detected, re-routed, completed elsewhere

Mechanism on landed machinery: runner death stops heartbeats →
lease (180 s) expires → sweeper requeues the retryable job →
another node claims attempt+1 → fencing rejects the dead attempt's
late posts. PROVEN for pool jobs with a waiter (§1.4). Missing:
detection that does not depend on a waiter (G1), and rerouting for
addressed jobs (G2, shared with direction 2).

**Slice B1 — Active sweeper + addressed-job reroute. THIS IS THE
FIRST BUILD SLICE (§6).**
- Repo (`fleet_jobs.py`, ~+120 lines): new pure function
  `reroute_decision(spec, claimed_info, node_seen_age_s, now)` →
  {action: none|requeue-same|requeue-pool|lost, reason}: on lease
  expiry of an ADDRESSED job, if the addressed node is seen-stale
  (> HEALTHY window 120 s) the requeue rewrites the pending spec to
  pool (`node: None`) and stamps `rerouted_from` + `reroute_reason`
  into the spec and lease.json; if the node is alive (partitioned
  runner, node still polling), the job requeues addressed — its
  node is the right place and fencing covers the zombie. Pool jobs
  keep today's path. `sweep_one()` applies it. Non-retryable and
  attempt-exhausted outcomes unchanged (`lost`, by name).
- Server (fleet-jobs-server.py, ~+70 lines): a background sweep
  thread (30 s cadence, server clock) running the mirrored
  `sweep_expired()` over claimed/; it is the ONLY new server thread
  and it reuses the mirrored sweep code the CLI already carries —
  the server gains the twin, it does not gain a second logic.
  Sweep actions append one line each to a `sweep.log` in the fleet
  root (job, action, attempt, reason) — the G7 cause trail for the
  automatic path.
- Dispatch CLI (~+30 lines): mirror `reroute_decision` so the
  CLI's lazy sweep and the server's active sweep cannot diverge;
  `job_state()` surfaces `rerouted_from` when present.
- Tests (~+180 lines, new `tests/test_fleet_jobs_failover.py`):
  fail-before/pass-after on: addressed+node-down → pool requeue
  with stamps; addressed+node-alive → addressed requeue; pool path
  unchanged; attempts cap still binds across a reroute; a rerouted
  job's attempt-1 posts fenced after attempt-2 claims.
- Size: **~400 lines total, one build slice, no live-kill test
  beyond a firm-node runner kill** (the §5.1 protocol re-run
  against the new sweeper, no waiter attached — that absence is
  the point of the test).

### Direction (2) — node drops mid-run → its jobs land elsewhere and complete

Mechanism: node drop = ALL its runners stop heartbeating at once.
Per-job leases still expire on the server clock (the server is on
seeker7, off the node — node death cannot take the state with it;
directory state is the design's strength here). With B1, every
retryable job on the node requeues; addressed ones reroute to pool
because the node is seen-stale; non-retryable jobs are `lost` at
expiry, by name — that IS the direction-(2) contract for them, and
the test must assert the named loss, not pretend otherwise.
Missing beyond B1: a node-level record and the PDU interplay (G4).

**Slice B2 — Node-down declaration + incident record.**
- Repo (~+80 lines): `node_down_nodes(seen, now, window_s=120)` pure
  function over seen.json (name the window once, reuse the existing
  120 s constant's value); sweep results gain a per-node rollup.
- Server (~+50 lines): the B1 sweep thread, when it reroutes or
  loses ≥1 job for a node it has declared down, writes
  `incidents/<node>-<epoch>.json` {node, declared_at, evidence:
  seen_age_s, jobs: [{job_id, action, attempt}]} — one record per
  incident, not per job. No new endpoint.
- Keeper interplay (no code; a note for the keeper brief): rule 18
  already PDU-cycles a node dark across two probes. When the node
  RETURNS, its runner restarts and finds its old jobs gone
  (requeued/rerouted, attempts fenced) — correct by fencing; the
  incident record is what the keeper cites when it closes the
  incident. A returning node must NOT get its old claims back.
- Tests (~+120 lines): two jobs on one dead node + one on a live
  node → exactly one incident record, live node's job untouched;
  node returning mid-sweep does not resurrect claims.
- Size: **~250 lines, one build slice.** Sequenced after B1
  (it annotates B1's actions; building it first would record
  incidents for a sweeper that doesn't run).

### Direction (3) — node WANTS to drop a job → shed without losing the run

This is the genuinely new machinery (G3, G5, G6). Design, in
Nomad-drain phase order and HTCondor-vacate semantics:

**Slice B3 — The shed verb: `POST /shed/<jobid>` + runner triggers.**
- Vocabulary first (repo, ~+60 lines): placement gains ONE optional
  field, `placement.shed: {on: ["thermal", "pressure"]}` — absent =
  never shed voluntarily (today's behaviour, byte-identical specs
  for jobs that don't declare it). Shed reasons are a closed enum:
  `thermal`, `pressure`, `spare-yield`, `operator`. A job may be
  shed only if it also declared `retryable: true`; `_validate_placement`
  rejects shed-without-retryable BY NAME at submit (a shed that
  loses the run is a contradiction the door can catch).
- Server (~+90 lines): `POST /shed/<jobid>` — attempt-fenced exactly
  like /heartbeat (X-Jobs-Node must own the claim, X-Jobs-Attempt
  must be current; stale → 409 STALE-ATTEMPT). On acceptance the
  server performs the requeue IMMEDIATELY (claimed→pending,
  lease.json gains {shed: true, reason, from_node, attempt}), i.e.
  the job is claimable elsewhere BEFORE the shedding runner kills
  its local copy — order matters: requeue-first means a runner that
  dies mid-shed has still shed; kill-first could strand the claim
  until lease expiry (correct but slow, and the test in §5.3
  measures the fast path). Response names the next attempt.
- Runner (~+110 lines): (a) a `_shed_job(job, reason)` helper —
  POST /shed, on 200 kill the job's process group (the spare-yield
  kill path, reused), post NOTHING further for that attempt (any
  late post is fenced anyway), release the budget in `_RUNNING`,
  log the shed with reason; (b) triggers, each opt-in per job via
  `placement.shed.on`: THERMAL — the existing 1 s sampler's
  TempPauseTracker is already paused (sustained ≥ceiling) AND the
  job has run ≥ a named grace (60 s; a job that starts into a hot
  node was admitted before the excursion — do not shed-loop it
  instantly), reusing the package-temp signal only, never a blind
  max; PRESSURE — MemAvailable below the reserve floor on 2
  consecutive telemetry ticks (the spare_yield_due consecutive-
  samples shape, not a single spike); (c) the spare-yield path is
  rerouted through `_shed_job(job, "spare-yield")` when the spare
  job is retryable+shed-declared, so G6 closes for declared jobs —
  undeclared spare jobs keep today's terminal `yielded` receipt.
- Dispatch CLI (~+20 lines): job_state surfaces shed lease.json
  fields (reason/from) like it surfaces requeues.
- Tests (~+200 lines, `tests/test_fleet_jobs_shed.py`): shed of a
  live claim requeues immediately with stamps; shed by wrong node /
  stale attempt → 409 by name; shed of non-retryable or
  shed-undeclared job → rejected by name; thermal trigger requires
  sustained pause + grace (single spike sheds nothing — the
  temp-ceiling lesson applied to running jobs); pressure trigger
  requires 2 consecutive low samples.
- Size: **~480 lines, one build slice** — the largest in Slice B,
  deliberately after B1/B2 so its live test rides a proven sweeper
  and incident record.

**Slice B4 — Whole-node drain (operator + voluntary) and the
force-unlock fast path.** (May be split if B3's test exposes heat
in the shed path; scoped as one for now.)
- Server (~+60 lines): `POST /drain/<node>` {deadline_s} writes
  `drains/<node>.json`; /offers and /fleet expose `node_draining`
  (a NEW field — the existing telemetry `draining` is admission
  drain and is not reused, §1.5). While a drain record stands, the
  server offers that node NOTHING (eligibility off, Nomad phase a).
- Runner (~+50 lines): on seeing its own drain (via a field on the
  /offers response or a /drain GET — implementer's choice, one of
  them, not both): stops claiming; for each running job —
  retryable+shed-declared → `_shed_job(job, "operator")`;
  otherwise let it finish (Nomad batch semantics); at deadline_s,
  remaining retryable jobs are shed regardless of declaration
  (the deadline is the operator's explicit override, recorded as
  reason `operator-deadline`); non-retryable jobs at deadline are
  reported, never silently killed — the drain record closes with
  their names as `left_behind`, and the operator decides.
- Force-unlock (G4 fast path, ~+40 lines across server+CLI): a CLI
  verb `force-reroute <jobid>` that applies B1's reroute immediately
  regardless of lease, requiring a `--evidence` string (e.g. "PDU
  cycled outlet 4, node dark 2 probes") which is written into
  lease.json. Fencing is the safety case; the evidence string is
  the audit case. No automatic trigger wires to this in Slice B —
  the keeper calls it when rule 18 fires.
- Tests (~+150 lines): drain stops offers; shed-declared job moves,
  undeclared finishes in place; deadline sheds a retryable
  undeclared job with the deadline reason; force-reroute before
  expiry + late attempt-1 result fenced.
- Size: **~300 lines, one build slice.**

**Explicitly NOT scoped in Slice B:** checkpoint/resume of any
kind; salvaging outputs/ from a dead node (impossible when the node
is the thing that died; for runner-only death the workdir survives
on the node — a salvage verb is a Slice C candidate, not B);
changing LEASE_DURATION_S or MAX_ATTEMPTS (180 s/3 are priced by
slice 6's live proof; B measures against them, it does not retune
them); any change to node_policy for 792b/9c2c.

## 5. Live-test protocols (run in the build slices, not this design)

Common rules for all three: jobs are synthetic sleep/heartbeat
argv jobs (a script that appends a tick line with hostname +
FLEET_JOB_ATTEMPT to its stdout every 5 s and exits 0 after its
duration) — no CPU burn, so no test cooks anything; every test job
declares cpu_slots=1 and a small mem_mib so slice-5b wrapping is
exercised but never approached; census is captured before and
after and must reconcile exactly; the passing evidence in every
case is files, not logs alone: result.json (exit, attempt, node),
lease.json stamps, and (B2+) the incident record.

### 5.1 Direction (1) — job dies mid-run (tests B1)
- Subject: one FIRM node (ccb0 — 16 cores, 15.5 GiB, firm; it
  carried slice 6's live proof). Job: POOL, retryable, 240 s tick
  job, submitted with NO waiter attached (no `wait()` polling —
  G1 is the thing under test).
- Trigger: at t≈60 s, SIGKILL the runner process on ccb0 only
  (job children orphan — §1.8 — and keep running; that is the
  honest shape of this failure).
- PASS evidence: server sweep.log shows the requeue within
  lease+one sweep cadence of the last heartbeat (≤ ~240 s from
  kill, measured, not asserted); a DIFFERENT firm node claims
  attempt 2; final result.json exit=0, attempt=2, node ≠ ccb0;
  a forged attempt-1 result post after completion is rejected
  409 STALE-ATTEMPT (re-run of slice 6's fence, now post-sweeper).
- FAIL if: nothing moves until a human reads state (G1 unclosed),
  or attempt 2 lands back on ccb0's restarted runner before any
  other node could claim (it may legitimately win the race AFTER
  restart — record which, don't fudge it).

### 5.2 Direction (2) — node drops mid-run (tests B1+B2)
- Subject: one FIRM node — 306e (firm, 16 cores; NOT 792b/9c2c,
  which are excluded from kill tests entirely, and not a
  spare-only node, whose loss proves less). Three jobs on it:
  (a) ADDRESSED retryable 300 s tick job — the G2 case;
  (b) POOL retryable 300 s tick job; (c) ADDRESSED non-retryable
  300 s tick job — the named-loss case.
- Trigger: PDU cycle of 306e's outlet under Pat's standing
  authority (rule 18 map; the build slice's brief names the
  outlet from the map at run time), mid-run at t≈60 s. This
  design slice authorises NO cycle; the B1/B2 build briefs carry
  the trigger explicitly.
- PASS evidence: node returns on its own after the cycle;
  (a) completes exit=0 at attempt 2 on another firm node, its
  spec/lease.json carrying rerouted_from=306e's node name;
  (b) completes exit=0 attempt 2 elsewhere; (c) is `lost` at
  lease expiry with lost.json reason "lease expired; job not
  retryable" — asserted as the CORRECT outcome; exactly one
  incident record for the node listing all three job actions;
  the returned 306e runner, once back, posts nothing that lands
  (any late post 409/403); census exact at the end.
- Thermal safeguard: the jobs are sleeps; the only heat in this
  test is the node's own reboot. 792b/9c2c are not touched.

### 5.3 Direction (3) — voluntary shed (tests B3, then B4)
- Subjects: 9c2c (spare-only) for the SIGNAL test, one firm node
  (9e06) for the REAL-HEAT test. 792b: telemetry-only — its temp
  and policy are read and cited; it runs nothing (policy none,
  §2), and any brief that schedules a job onto 792b to "test
  shed" is defective on its face.
- 9c2c signal test: SPARE-class, retryable, shed-declared
  {on:["pressure"]} 300 s tick job (sleep-class load only —
  9c2c idles at ~57 °C package per the 2026-12-28 temp-ceiling
  measurement; a sleep job does not move that materially).
  Trigger is INJECTED, not thermal: a test-only pressure signal
  (lowered floor via the job's declared spare ceiling, the
  existing spare-yield trigger shape) — the node is never heated
  to force the shed. PASS: /shed accepted, job requeued with
  reason spare-yield/pressure BEFORE the local kill lands,
  attempt 2 completes exit=0 on a firm node (spare job, firm
  nodes may take spare class), 9c2c package temp never exceeds
  its idle band +5 °C across the test (telemetry cited).
- 9e06 real-heat test: FIRM retryable shed-declared
  {on:["thermal"]} job on 9e06 with the runner started for the
  test with a LOWERED ceiling env (test ceiling ~10 °C above
  9e06's idle package temp, so a bounded, short CPU load crosses
  it sustained-10 s without approaching the real 85 °C ceiling;
  load stops the moment the shed fires). PASS: shed reason
  `thermal` in lease.json, attempt 2 completes elsewhere exit=0,
  the shedding runner's log shows pause-then-shed in that order,
  peak package temp cited and ≥15 °C below 85 °C.
- B4 drain test (same firm node, no heat): POST /drain with a
  120 s deadline while one shed-declared and one undeclared
  retryable job run; PASS: no new claims after the drain,
  declared job sheds immediately, undeclared job sheds at the
  deadline with reason operator-deadline, drain record closes
  with left_behind empty.

## 6. Sequencing and the first build slice

Order: **B1 → B2 → B3 → B4**, each landing before the next is
built (fixes land before the next test — a B3 built on a lazy
sweeper would test its shed against detection machinery that
isn't the shipped shape).

**Slice B's first build slice is B1 — active sweeper +
addressed-job reroute** (§4, ~400 lines incl. tests, fleet gate
at tip, STOP before merge train). Reasons, plainly: directions
(1) and (2) are both already 80% built — lease, fencing and
requeue are landed and live-proven for pool jobs — and the only
things standing between that proof and the QUEUE V bar are a
sweeper that runs without a waiter (G1) and a reroute for
addressed jobs (G2). B1 is the smallest slice that makes two of
the three named directions true, it creates the sweep.log cause
trail every later test cites, and B3's shed verb is strictly
easier to prove on top of an active sweeper than underneath one.
B3 is the largest and newest machinery; it goes third, not first,
because shed-without-detection would still lose runs whenever
nobody is watching.

## 7. Sources read for this design

Repo/operator code at 085fa60 (paths and line counts in the
header); TRACKER.md QUEUE item V; Slice A prior-art brief
(queue-v-slice-a-prior-art-2026-12-27.md — HTCondor claim.cpp /
vacate and Graphile force-unlock reads cited from it); slice-6
lease train report (queue-v-slice-a-lease-train-2026-12-28.md —
live lease/fencing proof); temp-ceiling measurement report
(2026-12-28 — 9c2c idle package ~57 °C, 792b ~47 °C, DTS swing
behaviour); Nomad official documentation via web search this run:
node drain command reference (drain semantics, deadline, -force),
server configuration reference (client heartbeat TTL/grace, node
down → allocations lost/disconnected and rescheduled, the TTL
tradeoff as Nomad itself states it), disconnect block reference
(replace/lost_after/reconcile — rejected in §3.1), and the
HashiCorp advanced-node-draining write-up (migrate stanza,
max_parallel, health-gated migration — partially rejected in
§3.1). One additional search (HTCondor vacate refresh) was
rate-limited by the search service and not retried; the HTCondor
material rests on the Slice A brief's in-code read, as cited.

Verification footer: raw records cited — fleet_jobs.py at
085fa60 (1,590 lines, read in full), fleet-job-runner.py
(1,122 lines), fleet-jobs-server.py (612 lines),
fleet-jobs-dispatch.py (770 lines), nodes.json census read live
this run (10 nodes), grep passes for shed/vacate/release/preempt,
sweep callers, server endpoints, and `yielded` consumers (all
zero-hit results stated as such above), slice-6 train report
§live proof lines 27–29, TRACKER.md QUEUE item V text.
This file ends with this footer.
