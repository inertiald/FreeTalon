# QUEUE V Slice C — DYNAMIC ROUTING/SCALING — design + scoping pass

Date: 2026-12-29 (PT). Slice type: DESIGN + SCOPING ONLY. No product
code was built, no job was submitted, no process was killed, no PDU
cycle was run, no GPU LLM was loaded in this slice. The hosted
advisory processes on seeker7 (Runner.Worker pid 2330435 and
`python -m unittest discover` pid 2330798, both since 03:31 for the
hosted Tests run) were observed with `ps` at run start and left
alone throughout.

Grounding, in the order it was read: TRACKER.md QUEUE item V
(2026-12-26 21:58 PT) for Slice C's exact wording; the landed repo
at origin/main **598ff5a3690771b3c87e943219eed7d1b2b195c6**
(ls-remote verified this run: local HEAD == origin/main ==
598ff5a) — `freetalon/orchestrator/fleet_jobs.py` (2,151 lines) and
`freetalon/orchestrator/claws/fleet.py` (`choose_node` and
`FleetClaw._execute` read in full); the standalone operator mirrors
on seeker7 — `freetalon-workspace/tools/fleet-job-runner.py`
(1,360 lines), `fleet-jobs-server.py` (1,022 lines),
`fleet-jobs-dispatch.py` (893 lines); the Slice B design report
(`stewbert/tracking/queue-v-slice-b-design-2026-12-28.md`,
32,428 B, footer verified in prior keeper runs) and the B4 build
report (`queue-v-slice-b-b4-build-2026-12-29.md`, 9,322 B, read in
full this run); the live census + telemetry + seen files in
`freetalon-workspace/fleet-jobs/` read this run (values in §1.4).

QUEUE V Slice C text, verbatim from TRACKER.md QUEUE item V:
"**Slice C — DYNAMIC ROUTING/SCALING:** placement by live capacity
(load, free RAM, temperature), not static policy alone; tests:
oversubscribe one node → show the spill; oversubscribe the fleet →
show clean queueing/refusal semantics."

Vocabulary used honestly throughout: this fleet is FIXED — ten
nodes, no provisioner, no resource manager that can create an
eleventh. "Scaling" in Slice C therefore cannot mean what it means
in Dask/Kubernetes (launch/retire workers). It means two things
this channel can actually do: (a) each node's effective concurrency
budget scales up and down with its live load/temperature, and
(b) placement and queue behaviour scale from one node to the whole
fleet without changing shape. Any design that implies node
autoscaling is a lie about this fleet. §7 names it as out of scope.

---

## 1. What Slices A + B landed that Slice C builds on (verified in code at 598ff5a)

1. **A shared placement function exists — but only on one path.**
   `choose_node()` (`claws/fleet.py:134`) picks a node from census
   facts, never a name: eligibility = healthy runner (seen ≤120 s) +
   census core/RAM floors + advertised GPU when required + census
   `node_policy` allowing the job's class + declared fit when the
   caller passes resources (live `slots_used` subtracted from census
   slots; `mem_mib` vs RAM − reserve) + a FRESH live temperature
   at/above the census ceiling makes the node ineligible. Ranking
   (Slice A slice 4 hybrid): if any eligible node carries a fresh
   temperature, nodes with ≥10 °C headroom are "comfortable" and
   rank by best fit (least free slots after placing), ties by name;
   if none is comfortable, greatest headroom wins; if NO eligible
   node carries a fresh temperature, the historical ranking stands
   (lowest live load-per-core, ties toward more cores, then name).
   Every rejection is named in the `FleetPlacementError` string.
2. **The pool path does not use it.** Pool jobs (`node: null`) are
   placed by PULL: the server's `_offers(node)`
   (fleet-jobs-server.py:599; repo twin
   `FleetJobsDispatcher.pending_offers`) returns the node's
   addressed jobs plus every pool job its census policy allows,
   **oldest first (submitted_at, job_id) — no scoring, no fit
   filter beyond `pool_eligible()` (policy/class only) and the B4
   drain check**. Each runner polls /offers every 10 s, iterates
   the list in order, and claims the first jobs its LOCAL
   `admission_fits()` accepts (declared slots summed vs budget,
   declared mem vs RAM − reserve, live MemAvailable floor as a
   candidate veto, temperature pause). "Spill" today is emergent
   and unsteered: a full or hot node simply does not claim, and
   whichever eligible runner polls first wins the job — a race,
   not a placement decision. Nothing records why a job landed
   where it did.
3. **Admission / temperature machinery (landed, reused as-is).**
   Telemetry carries {temp_c, running, slots_used, slots_total,
   draining} (`telemetry_signal()`, TELEMETRY_SIGNAL_FIELDS); the
   runner samples package temperature at 1 s (coretemp "Package
   id 0" only, `select_package_temp()`), pauses NEW admissions
   after ≥3 consecutive ≥ceiling samples spanning ≥10 s
   (`TempPauseTracker`, ceiling 85 °C, hysteresis 5 °C), caps a
   node whose temperature cannot be read
   (`effective_slots()` / UNKNOWN_TEMP_SLOT_CAP), and B3/B4 added
   the shed verb, drain, and force-reroute on top. Slice C changes
   none of this machinery; it consumes its outputs.
4. **Live signals already collected (read this run).** The server's
   telemetry.json carries, per node, at ~30 s cadence:
   {load1, cpu_busy_pct, mem_avail_pct, temp_c, running,
   slots_used, slots_total, draining, gpu_pct, ts}. Live snapshot
   this run (all 10 nodes fresh, ages 2–28 s): firm = 306e, 77fa,
   8abf, 9c42, 9e06, ccb0, cdb1 (slots 4–8, ceilings 85 °C);
   spare-only = 9c00 (temp 65 °C), 9c2c; none = 792b. One value
   matters for §2: **8abf reported mem_avail_pct 38.7% while every
   other firm node sat at 92–97%** — a live free-RAM difference
   the current placement machinery cannot see (§2, C3).
   Census slots are static (cores//2, the Slice A measured knee);
   node_policy binds until the packing work re-measures a class —
   Slice C does not re-measure any class.
5. **Submit-time refusal exists for exactly one case.**
   `_validate_placement()` fails a declaration BY NAME at submit
   when no node in the census could EVER satisfy it (cpu_slots
   above the census max, mem_mib above the max usable). That is
   the never-fits refusal. There is no second refusal case and no
   queue bound (§2, C5).
6. **Slice B's server precedent.** B1 gave the server its first
   background thread (30 s sweeper over claimed/, sweep.log cause
   trail); B2 added incident records; B4 added drains/ + the
   /drain verbs and claim refusal for a draining node. A server
   that holds census + telemetry + seen and already runs a sweep
   thread is the natural home for a global placement view — Slice
   C's design puts steering there rather than inventing a new
   daemon, and follows the same repo-contract-first + inline
   mirror pattern every Slice A/B slice paid for.

## 2. The gaps, named (grep-verified at 598ff5a)

Method: grep passes over fleet_jobs.py, claws/fleet.py, and the
three standalone mirrors this run; zero-hit results are stated as
such. Gap numbering is Slice C's own (C1–C8), continuing Slice B's
practice of G1–G7 for its slice.

- **C1 — Two placement logics, and the channel's main flow uses
  neither scoring path.** `choose_node` serves only FleetClaw
  (executor plan nodes). The operator CLI / pool flow — the flow
  the suite gate, the clean-room shards, and every QUEUE V live
  proof actually run on — places by FIFO pull + local admission
  (§1.2). The server's `_offers` contains no score, rank, or fit
  function at all (grep: the only ordering key is
  (submitted_at, job_id)). Dynamic routing cannot be added to
  "the placement function" because for most jobs there isn't one;
  it has to be built where the pool actually flows.
- **C2 — `choose_node`'s declared-fit is dead in production.**
  `FleetClaw._execute` calls `choose_node(...)` WITHOUT the
  `cpu_slots=` / `mem_mib=` arguments (grep this run: the only
  callers passing them are tests/test_fleet_jobs_pool.py:167–208).
  The claw also builds a placement spec only for spare jobs, so a
  firm plan node's declared resources never reach the submitted
  spec either. The slice-4 feasibility machinery is tested and
  unused — the exact residency-is-not-serving shape, one level
  down: the capability is resident in the library and serves no
  production placement.
- **C3 — Live free RAM is collected and never consumed.**
  `merge_live_telemetry()` merges exactly one live field into the
  census entry's metrics: load1. `mem_avail_pct` and
  `cpu_busy_pct` ride telemetry.json (§1.4) but no placement,
  offer, or admission-ranking code reads them (admission uses the
  runner's own local MemAvailable as a veto, which is correct
  locally and invisible globally). Consequence, live this run:
  8abf at 38.7% available memory is indistinguishable to
  `choose_node` from ccb0 at 94.0% — both are scored on census
  RAM − reserve. QUEUE V names "free RAM" as a placement signal;
  today it is a telemetry decoration.
- **C4 — In the normal (temperature-known) branch, load leaves
  the ranking.** When any eligible node has a fresh temperature —
  the fleet's steady state, 10/10 fresh this run — `choose_node`
  ranks by temp headroom + best fit ONLY; load-per-core survives
  solely as the spare-class gate. A node at load-per-core 1.8 and
  a node at 0.05 with equal headroom and equal free slots tie,
  broken by NAME. The pre-slice-4 load ranking still exists but
  only in the branch that runs when temperature telemetry is
  entirely absent. QUEUE V names "load" first among its signals;
  in the live branch it is the one signal not used.
- **C5 — No queueing semantics at all.** Grep for queue_depth,
  max_pending, queue_timeout, pending_age, backpressure across
  repo + mirrors: zero hits. Concretely: (a) a pending job has no
  maximum age — if no node ever claims it, it sits in pending/
  forever, silently; `wait()` timing out is a property of the
  WAITER, and the job remains queued with no named state, no
  record, and no terminal outcome; (b) FleetClaw does the
  opposite — on `FleetPlacementError` it fails the plan node
  IMMEDIATELY, even when the ineligibility is transient (all
  nodes hot/full right now), so the claw has fail-fast where the
  pool has wait-forever and neither has QUEUED-with-a-bound;
  (c) there is no submit-time refusal for a job whose eligible
  set is empty BY POLICY (e.g. a firm job when every firm node
  were policy none) — never-fits checks capacity only, not the
  policy/class intersection, so a permanently unplaceable job is
  accepted and pends forever. The QUEUE V fleet-oversubscription
  test ("show clean queueing/refusal semantics") has, today,
  literally nothing to assert: no queue state, no bound, no
  refusal beyond never-fits capacity.
- **C6 — Capacity does not scale: the slot budget is a census
  constant.** slots = cores//2 is stamped into the census once;
  `effective_slots()` derates ONLY for unknown temperature. A
  node whose load-per-core is pinned above 1.0 by outside work,
  or whose temperature is climbing toward (but below) the
  sustained-pause ceiling, keeps admitting at full budget until
  the binary pause fires. There is no graded response, no
  hysteresis on recovery beyond the temp pause's 5 °C, and the
  telemetry `slots_total` a node reports is its static budget,
  so the server's global view cannot even see a node protecting
  itself. (Dask's wait_count lesson, §3.3, applies: any derating
  must require consecutive calm/hot ticks, never one sample.)
- **C7 — No placement decision record on the pool path.**
  `choose_node`'s rejections exist only inside an exception
  string when placement FAILS; a successful pool claim records
  {node, attempt} in claimed.json and nothing else — no score,
  no runner-up, no reason this node rather than another. B1's
  sweep.log gave failover a cause trail; routing has none. The
  QUEUE V spill test therefore cannot today distinguish "the
  job spilled because the target was full" from "another runner
  happened to poll first" — and a test that cannot tell those
  apart proves nothing.
- **C8 — No priority, no aging: starvation is unpriced.** Grep
  for `priority` across fleet_jobs.py, claws/fleet.py, and the
  server: zero hits. Offers are strict FIFO per node and every
  runner iterates the same head-first list; a large job
  (cpu_slots near a node's whole budget) that never fits
  alongside the stream of small jobs ahead of it has no aging
  mechanism to ever raise its claim — combined with C5's missing
  queue bound, it pends forever AND silently. Slice C does not
  need user priorities (single-operator fleet, §3.2), but it
  does need aging, because aging is what makes a steering
  window (C2-slice design, §4) safe against starvation.

What is NOT a gap, stated so the build does not re-buy it:
feasibility by policy/class/drain/down-staleness (landed, §1.1–
1.3); never-fits refusal (landed, §1.5); per-node admission
arithmetic incl. the MemAvailable veto (landed, runner-local,
correct); temperature eligibility and the sustained-pause rule
(landed); failover/shed/drain (Slice B, complete). Slice C is
routing, queueing, and budget scaling ONLY.

## 3. Prior art, read for this slice

Method note: this pass read Nomad's official advanced-scheduling
documentation in full via the web (developer.hashicorp.com), the
HTCondor matchmaking material (Univ. of Wisconsin CHTC
administration-basics deck and the HTCondor manual's
user-priorities/negotiation page, via search results), and Dask's
official adaptive-deployments documentation in full via the web
(docs.dask.org). The Slice B design's in-code HTCondor read
(vacate/claim) is cited from that report where relevant, not
re-derived here.

### 3.1 Nomad — feasibility first, then score a FEW feasible nodes (the primary model)

- **Two phases, strictly ordered.** The scheduler first runs
  feasibility checking (constraints filter the cluster to nodes
  that can possibly run the job), then scores the feasible set
  and picks the best. TAKE: this is exactly the shape §4 adopts —
  feasibility stays where it already lives (policy, drain, temp
  ceiling, declared fit, admission arithmetic) and Slice C adds
  ONLY the scoring phase the pool path lacks. REJECT nothing
  about the phase split; it is the design.
- **Binpacking is the default ranking, and Nomad bounds how many
  nodes get scored** (batch: the first 2 feasible nodes when no
  affinity/spread is declared; service: min 2 / log2(N)) because
  scoring the whole cluster per allocation is scheduler cost
  with diminishing returns, and the bound adds placement
  randomness that reduces contention. TAKE, scaled down: at 10
  nodes the whole feasible set is ≤7 firm nodes — score them
  all, the bound is ceremony at our scale; but DO take the
  contention observation seriously: deterministic best-node
  steering makes every submitter prefer the same node, which is
  why §4's steering is a claim WINDOW with an aging escape, not
  a hard assignment. REJECT: affinity/spread blocks and
  preemption (no multi-tenant preference language is needed;
  our jobs declare resources and class, nothing else).
- **Unplaceable is a state, not an error.** A Nomad allocation
  whose constraints no node satisfies stays pending (evaluation
  blocked) — visible, named, and revisited when the cluster
  changes. TAKE: QUEUED as a first-class, observable state with
  a bound (§4, C3-slice) is Nomad's pending, plus the one thing
  Nomad leaves to the operator that our queue text demands be
  mechanical: a terminal outcome when the bound expires.

### 3.2 HTCondor — matchmaking: Requirements both ways, Rank picks among matches

- **The match is bilateral.** A job's Requirements and a
  machine's Requirements must BOTH evaluate true; Rank (a float,
  higher preferred) then chooses among the matches, with the
  machine's Rank breaking toward its own preference. TAKE:
  (a) the bilateral shape is already ours in embryo — the job
  declares (placement) and the node refuses (policy/admission);
  §4 makes the node's side a scored preference instead of a
  binary race, without any expression language; (b) Rank as ONE
  float with named components — §4's score is a deterministic
  tuple, not an expression, but it keeps Rank's property that
  the choice among feasible nodes is a single comparable value
  a log line can carry (C7's decision record). REJECT: the
  ClassAd expression language itself (a schema-free expression
  evaluator is a new language to test, secure, and mirror four
  ways — the Slice A prior-art pass already rejected ClassAd
  rank expressions for the shed decision, and the reasoning is
  unchanged), and user priorities / fair-share negotiation
  (the negotiator's EUP pie-slicing serves competing users;
  this fleet has one operator and one queue — aging, §2 C8, is
  the fairness mechanism that fits).
- **Negotiation is periodic, not per-submit.** The negotiator
  runs cycles over the queued jobs and the advertised machines.
  TAKE: §4's steering is computed on the server's existing
  sweep cadence and the runners' existing 10 s poll, not by a
  new per-submit negotiation round — the channel's rhythm
  already is a negotiation cycle; Slice C makes it informed.

### 3.3 Dask — adaptive scaling heuristics (taken for the budget, rejected for the fleet)

- **Target from pending work + per-worker memory/idle state.**
  Dask's scheduler derives a target worker count from
  cumulative expected runtime of pending tasks / target_duration,
  clipped to [minimum, maximum], and prefers retiring idle,
  low-data workers. TAKE: the CLIP and the hysteresis, not the
  target: §4's per-node budget scaling is a clipped derating
  (floor 1 slot, ceiling the census budget) driven by sustained
  signals, and scale-UP requires `wait_count`-style consecutive
  calm ticks (Dask retires a worker only after several
  consecutive cycles agree) — one hot sample never moves the
  budget, mirroring the temp machinery's sustained-sample rule.
  REJECT: worker launch/retirement itself (the scheduler "does
  not know how to launch workers" and neither do we — there is
  no resource manager under this fleet, §0), and expected-runtime
  estimation (our argv jobs declare no runtime and the channel
  keeps no per-function history; a target built on invented
  runtimes would be a fabricated signal).

### 3.4 What was NOT taken from anywhere

Work stealing (Dask) — rejected for the third time, same reason
as Slice A §2.4 / Slice B §3.4: stealing moves unstarted tasks
between workers inside one scheduler's memory; our claims are
directory leases with fencing, and B1/B3 already move work at
the only safe boundaries (lease expiry, shed). Slice C steers
UNCLAIMED jobs only; it never reassigns a running one.

## 4. The design, as scoped build slices

Naming note: the build slices below are C1–C4; the gaps in §2
are also numbered C1–C8. Where both could be meant, the text
says "gap C<n>" or "slice C<n>" explicitly.

Conventions for every slice: repo contract first in
`freetalon/orchestrator/fleet_jobs.py` + tests, then the inline
mirrors in server / runner / dispatch CLI, cross-checked the way
Slices A/B did. Estimates are new lines including tests, across
all files. Every slice ends with a fleet gate at its tip and
STOPs before its merge train, per standing practice. No slice
changes node_policy for any node, LEASE_DURATION_S,
MAX_ATTEMPTS, the census slot knee, or the temperature ceiling
machinery.

**The shared scoring contract (defined once, in C1).**
Feasibility (unchanged, landed): policy allows class; node not
draining (B4), not down-stale (seen ≤120 s), not temp-paused;
declared fit vs free slots and usable memory; spare gate for
spare class. Score, for a feasible (job, node) pair, is the
deterministic tuple, compared lexicographically, all components
computed from signals already in census + telemetry.json:

    (temp_band, best_fit_slots, load_per_core, mem_avail_pct desc, name)

- temp_band: 0 = comfortable (headroom ≥10 °C, the landed
  threshold), 1 = warm (0 < headroom < 10 °C), 2 = unknown temp
  (eligible only under the landed unknown-temp slot cap; never
  preferred over a known-temp node). A node at/above ceiling is
  infeasible, not band 2 (landed rule).
- best_fit_slots: free slots AFTER placing this job (landed
  slice-4 packing preference: least leftover wins — packing is
  the measured Slice A behaviour and Slice C does not un-choose
  it).
- load_per_core: fresh load1 / cores (fixes C4: load re-enters
  the ranking in the live branch, below fit, above memory).
- mem_avail_pct: the live telemetry field, merged at last
  (fixes C3); a node with no fresh mem figure sorts below any
  node with one, never above.
- name: deterministic final tie-break (landed convention).

Stale telemetry (>90 s, the landed TELEMETRY_MAX_AGE_S) never
contributes a component: the pair is scored on census fields
only and temp_band 2 / load sorts last-but-finite, exactly the
honesty rule `merge_live_telemetry` already applies to load1.

### Slice C1 — One scoring function, wired into the claw. THIS IS THE FIRST BUILD SLICE (§6).

- Repo (`fleet_jobs.py`, ~+110 lines): new pure function
  `placement_score(offer, node, census_entry, telemetry_entry,
  now)` → (feasible: bool, rejection: str | None, score: tuple),
  implementing the contract above over the EXISTING helpers
  (`node_policy_for`, `policy_allows_class`,
  `census_capacity_fields`, `resolve_offer_resources`,
  `telemetry_signal`); `merge_live_telemetry` (claws/fleet.py)
  extended to merge `mem_avail_pct` + `cpu_busy_pct` alongside
  load1 under the same freshness rule.
- Claw (`claws/fleet.py`, ~+60 lines): `choose_node` refactored
  to consume `placement_score` (its rejection strings stay
  byte-compatible — the pool tests pin several);
  `FleetClaw._execute` now passes the plan node's declared
  `cpu_slots`/`mem_mib` (from its placement/resources config)
  into `choose_node` AND into the submitted placement spec for
  firm jobs, closing C2; lineage gains the winner's score tuple
  + the runner-up's, so a claw placement is auditable (first
  half of C7).
- Tests (~+180 lines, extend tests/test_fleet_jobs_pool.py +
  new tests/test_fleet_jobs_scoring.py): fail-before/pass-after
  on: mem-tight node (38.7%-style fixture) loses to an identical
  mem-free node; loaded node loses to idle node at equal
  headroom/fit (C4); unknown-temp node never beats a known-temp
  comfortable node; stale telemetry contributes nothing;
  claw-level test that a declared cpu_slots=6 plan node is
  refused by name on a 4-slot node instead of landing there.
- Size: **~350 lines total, one build slice, no live test beyond
  the existing gate** (the function is pure; the live proofs
  ride C2/C3 where routing actually changes).

### Slice C2 — Server-steered pool routing: the spill, made deliberate.

- Server (~+140 lines): the B1 sweep thread's cadence (30 s)
  gains a routing pass: for each pending POOL job it computes
  `placement_score` against every healthy node's fresh
  telemetry and records the best feasible node as the job's
  **preferred node** in a routing record
  (`routing/<job_id>.json`: {preferred, score, runner_up,
  computed_at, components}) — the C7 decision record for the
  pool path. /offers for a non-preferred node carries the job
  with `steered_until` = submitted_at + WINDOW (WINDOW = 20 s,
  named constant, ≈2 runner polls); a non-preferred runner's
  claim during the window is refused BY NAME (409
  STEERED-TO-<node> — fencing vocabulary, not a silent skip);
  after the window, or immediately if the preferred node goes
  down-stale/draining/hot, the job is open to every feasible
  node. **Aging escape (C8):** the window applies only while
  the job's pending age < 120 s; past that the job is
  unsteered, permanently for that submission — steering can
  delay a claim by at most one window, ever.
- Runner (~+40 lines): on a STEERED refusal it logs and moves
  to the next offer (the refusal is information, not an error);
  no other runner change — local admission remains the final
  authority, so a preferred node that filled up since the
  routing pass simply doesn't claim, and the window expiry is
  the fallback. Addressed jobs are never steered (an address
  is the submitter's explicit routing decision; B1's reroute
  already handles its failure).
- Dispatch CLI (~+20 lines): job_state surfaces the routing
  record (preferred node + score) for a pending pool job.
- Tests (~+200 lines, new tests/test_fleet_jobs_routing.py):
  steered claim refused by name inside the window, accepted
  after; preferred node dying mid-window opens the job at
  once; aging escape at 120 s; addressed job untouched by
  steering; routing record contents exact.
- Size: **~400 lines, one build slice.** Live proof = §5.1.

### Slice C3 — Queueing + refusal semantics: QUEUED is a state with a bound.

- Vocabulary (repo, ~+50 lines): placement gains ONE optional
  field, `queue_timeout_s` (positive number; absent = the
  channel default, named constant DEFAULT_QUEUE_TIMEOUT_S =
  3600 — a default exists so the bound is universal, and it is
  generous because suite-gate waits are legitimately long;
  tests and short jobs declare smaller). `_validate_placement`
  rejects a non-positive value BY NAME, and gains the C5(c)
  check: when a census is supplied and the job's class is
  allowed by NO node's policy (policy/class intersection
  empty), submit refuses BY NAME ("no node policy admits class
  …") instead of accepting a permanently unplaceable job.
- Server (~+80 lines): the sweep thread also ages pending/:
  a job pending past its queue_timeout_s moves to done/ with
  a `queue_expired.json` {job_id, submitted_at, expired_at,
  queue_timeout_s, last_routing: <preferred node + score or
  the named reason no node was ever feasible>} — the terminal
  record C5 lacks, in the lost.json family shape. /fleet gains
  a `queue` summary {pending_count, oldest_pending_age_s} so
  the dashboard/keeper can see a queue being a queue.
- Claw (~+40 lines): `FleetPlacementError` splits by cause —
  never-fits / policy-empty still fail immediately BY NAME
  (landed behaviour); transiently-unplaceable (feasible set
  non-empty, all busy/hot) now SUBMITS as a pool job and waits
  up to the job's queue_timeout_s, reporting status `queued`
  with age in lineage instead of failing the plan node.
- Dispatch CLI (~+20 lines): job_state for a pending job shows
  QUEUED + age + bound; for an expired one, the
  queue_expired record.
- Tests (~+160 lines, new tests/test_fleet_jobs_queue.py):
  expiry at the bound with the exact record; a job claimed
  before its bound never expires; policy-empty refused at
  submit by name; claw transient case queues, permanent case
  fails; default bound applies when undeclared.
- Size: **~350 lines, one build slice.** Live proof = §5.2.

### Slice C4 — Dynamic concurrency budget: the "scaling" leg.

- Runner (~+90 lines): `effective_slots()` gains a derating
  input beside the landed unknown-temp cap: a per-node
  **load/thermal derate factor** computed by a small tracker in
  the 1 s temp sampler's family — sustained load-per-core
  ≥1.0 across ≥3 telemetry ticks (30 s cadence; the
  consecutive-samples shape of `spare_yield_due` /
  `TempPauseTracker`, never one spike) steps the budget down
  (budget → ceil(budget/2), floor 1); temperature within
  10 °C of ceiling applies the same step (it composes with,
  and never replaces, the landed sustained pause at the
  ceiling itself). Recovery requires ≥3 consecutive calm
  ticks (load-per-core <0.5 AND headroom ≥15 °C) per step up,
  ceiling = census budget — Dask's wait_count hysteresis
  (§3.3) in the channel's own idiom. The derated budget is
  what admission spends and what telemetry reports as
  slots_total, with a new additive telemetry field
  `slots_budget_census` so the server can tell a derated node
  from a small one (telemetry_signal gains the field,
  degrading to None like its siblings).
- Repo (~+40 lines): `effective_slots` contract extended +
  the derate tracker as a pure function the tests pin (the
  runner mirrors it inline, per the standing mirror rule).
- Server (~+10 lines): /fleet surfaces both slot figures
  (already a passthrough of telemetry; the census figure is
  already in the doc).
- Tests (~+120 lines, extend tests/test_fleet_jobs_admission.py
  or new test_fleet_jobs_derating.py): derate after 3 hot
  ticks, no derate on 2; floor 1; recovery only after 3 calm
  ticks; derating composes with the unknown-temp cap (min
  wins); telemetry carries both figures.
- Size: **~260 lines, one build slice.** Live proof: a bounded
  CPU load on ONE firm node (the §5.3 shape, load not heat —
  budget derates on load while package temp stays ≥15 °C
  below ceiling; load stops the moment the derate is observed
  in telemetry) shows slots_total stepping down and the node's
  claims thinning, then recovering after the calm ticks.

**Explicitly NOT scoped in Slice C:** Slice E (node-run LLM
against the pool — separate slice, separate lane rules);
checkpoint/resume or live migration of a running job (does not
exist, §0 of Slice B's design, unchanged); fleet membership
autoscaling / node provisioning / PDU-driven capacity (no
resource manager exists to take the request, §3.3); user
priorities, preemption, fair-share (single-operator fleet,
§3.2); a ClassAd-style expression language (§3.2); re-measuring
node classes or moving any node's policy (792b stays none,
9c2c/9c00 stay spare-only until the PACKING work re-measures —
Slice C consumes policy, it does not relitigate it); GPU
placement beyond the landed require_gpu census flag; any change
to the suite-gate/clean-room sharding (Slice D's ground).

## 5. Live-test protocols (run in the build slices, not this design)

Common rules: synthetic sleep/tick argv jobs only (the Slice B
§5 job shape — a script ticking hostname + FLEET_JOB_ATTEMPT
every 5 s, exit 0 at duration) — no CPU burn except §5.3's
bounded load, so no test cooks anything; every job declares
cpu_slots + a small mem_mib; census (pending/claimed/done
counts) captured before and after and must reconcile exactly;
passing evidence is files — result.json (exit, attempt, node),
routing records, queue_expired records, telemetry snapshots —
not logs alone. **792b runs nothing in any Slice C test**
(policy none — it is a telemetry-only subject, and any brief
that schedules a job onto it is defective on its face).
**9c2c takes no firm job and no heat**: it may appear only as a
spare-class participant with sleep-class load and INJECTED
signals, exactly as in Slice B §5.3; neither test below needs
it, and both are specified without it.

### 5.1 Oversubscribe ONE node → show the spill (tests C2, rides C1's scoring)

- Setup: pick the firm node the routing pass scores best for a
  declared shape (expected: a 16-core/8-slot firm node; the
  test reads the routing record rather than assuming which).
  Submit, as one run, N+2 POOL firm jobs where N = that node's
  slot budget, each cpu_slots=1, duration 120 s, all submitted
  within one routing cadence so the queue forms at once.
- PASS evidence: the first N claims land on the preferred node
  (routing records name it, scores cited); jobs N+1 and N+2
  are claimed by the runner-up node(s) — either inside the
  window by STEERED-refusal-then-window-expiry, or after the
  preferred node's slots filled and its score collapsed —
  with routing records showing the score change that moved
  them; every job completes exit=0 attempt=1; NO job is
  claimed by 792b or by a spare-only node (firm class);
  census exact at the end. The spill is proven by the routing
  records + result nodes together — a result-node list alone
  (which could be poll luck, C7) does not pass.
- FAIL if: any job waits for the preferred node while another
  firm node idles with free slots past one window + one poll
  (steering became assignment), or any claim lands on a node
  whose routing record scored it infeasible.

### 5.2 Oversubscribe the FLEET → clean queueing/refusal (tests C3)

- Setup: submit POOL firm jobs totalling MORE declared
  cpu_slots than the whole firm fleet's budget (sum of firm
  census slots = 8+4+8+8+8+8+8 = 52 at this census; the test
  computes the sum from the live census, never hardcodes it),
  each cpu_slots=4, mem_mib small, duration 180 s,
  queue_timeout_s=150 declared on the LAST TWO jobs only.
- PASS evidence, three named outcomes in one run: (a) the
  first wave claims across firm nodes until the fleet is
  full — claims stop at the budget, no node over-admits
  (slots_used never exceeds budget in telemetry); (b) the
  excess jobs sit in pending/ in named QUEUED state — the
  CLI//fleet queue summary shows their count and age while
  they wait, and the ones without a declared timeout claim
  in order as the first wave finishes (queueing, not loss);
  (c) the two jobs with queue_timeout_s=150 that are still
  unclaimed at their bound move to done/ with
  queue_expired.json naming the bound and the last routing
  state — a clean refusal, terminal and recorded, not a
  silent pend. Plus the door test: one job with cpu_slots
  above the census max is refused at submit BY NAME
  (landed never-fits, re-asserted), and one firm-class job
  submitted against a test census whose firm policies are
  all none is refused at submit BY NAME (new C5(c) case).
  Census exact at the end; zero jobs lost without a record.
- Thermal safeguard: all jobs are sleeps; the fleet "full" is
  a slot-accounting fact, not a heat event. 9c2c/792b are not
  in the eligible set for firm jobs and are asserted untouched
  (zero claims) rather than used.

### 5.3 Budget derating under load (tests C4)

- Subject: one firm node (9e06, the B3/B4 proof node). A
  bounded CPU load (nice'd, core-counted, hard-stopped at
  120 s) drives load-per-core ≥1.0 sustained; PASS: telemetry
  shows slots_total stepping down after ≥3 ticks with
  slots_budget_census unchanged, the node's new claims thin
  to the derated budget, load stops on observation, and
  after ≥3 calm ticks the budget steps back up; peak package
  temp cited and ≥15 °C below the 85 °C ceiling throughout.

## 6. Sequencing and the first build slice

Order: **C1 → C2 → C3 → C4**, each landing before the next is
built (fixes land before the next test — a C2 built on an
unshared scoring function would steer by logic the claw
doesn't use, and the two would diverge exactly as C1 warns).

**Slice C's first build slice is C1 — one scoring function,
wired into the claw** (§4, ~350 lines incl. tests, fleet gate
at tip, STOP before merge train). Reasons, plainly: gap C2 is the
worst gap (the production placement path ignores declared
resources) and slice C1 closes it with the smallest possible change
— pass two arguments that already exist, and build the spec
that already validates. The scoring function has to exist as
ONE pure, test-pinned contract before the server may steer by
it (C2) or expire queues by its reasons (C3); building steering
first would put a second, divergent scorer in the server —
the triple-mirror divergence Slices A/B spent real effort
preventing. C4 goes last because derating changes the budget
every other slice reads; it is safest once scoring, steering,
and queueing all consume the budget through the same function.

## 7. Sources read for this design

Repo/operator code at 598ff5a: fleet_jobs.py (2,151 lines —
placement, offers, admission, telemetry, validation sections
read in full), claws/fleet.py (choose_node + FleetClaw._execute
read in full), fleet-job-runner.py (1,360 lines — admission loop
+ telemetry), fleet-jobs-server.py (1,022 lines — _offers,
_fleet_doc), fleet-jobs-dispatch.py (893 lines); grep passes for
choose_node callers, queue/backpressure vocabulary, and
`priority` (zero-hit results stated as such in §2); live
nodes.json census + telemetry.json + seen.json read this run
(10 nodes, values in §1.4). TRACKER.md QUEUE item V (Slice C
text quoted in the header). Slice B design report
(queue-v-slice-b-design-2026-12-28.md, 32,428 B) and B4 build
report (queue-v-slice-b-b4-build-2026-12-29.md, 9,322 B).
Prior art via web this run: Nomad official documentation —
"Advanced job scheduling" (developer.hashicorp.com/nomad/docs/
job-scheduling: binpacking default, feasibility-then-score,
node-limit-for-feasibility-checks and its contention rationale)
read in full; HTCondor — CHTC "HTCondor Administration Basics"
(ClassAds, Requirements/Rank matchmaking) and the HTCondor
manual's "User Priorities and Negotiation" page (negotiator
cycle, EUP) via search results; Dask official documentation —
"Adaptive deployments" (docs.dask.org/en/stable/adaptive.html:
target heuristic, clipping, wait_count hysteresis, the
resource-manager dependence) read in full.

Verification footer: raw records cited — git ls-remote origin
main == 598ff5a3690771b3c87e943219eed7d1b2b195c6 (this run);
fleet_jobs.py 2,151 lines and claws/fleet.py at that commit;
runner/server/dispatch mirrors 1,360 / 1,022 / 893 lines;
nodes.json + telemetry.json + seen.json live reads (10 nodes,
telemetry ages 2–28 s, 8abf mem_avail_pct 38.7% vs firm peers
92–97%); grep results quoted in §2 (choose_node resource
callers = tests only; queue vocabulary and `priority` = zero
hits); Slice B design 32,428 B; B4 build report 9,322 B;
TRACKER.md QUEUE item V text; the three prior-art sources in
§7. Hosted advisory pids 2330435 / 2330798 observed at run
start and never touched.
This file ends with this footer.
