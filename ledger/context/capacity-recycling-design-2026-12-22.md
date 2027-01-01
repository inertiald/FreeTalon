# QUEUE O — Capacity Recycling: Design Slice (2026-12-22)

Design only. No code changed, no jobs submitted, no GPU touched (run 100
was live on seeker7's GPU throughout: 99% util, 72°C, 299W at check-in).

Pat's frame, as designed against: a run completing at ~60% speed over
device pairs beats waiting for the single best node; projects declare
needs, never machine names; the fleet is addressed at any granularity
through endpoints + schema — and a schema cannot conjure a capability,
so every shape below names the literal existing endpoint / tool /
resource it maps to, or is explicitly filed as a capability gap that
must be built first.

---

## 1. What the channel actually is today (grounded, file:function)

### Submit / spec / results path
- `freetalon/orchestrator/fleet_jobs.py : FleetJobsDispatcher.submit(run_id, node, argv, env, inputs_tar, timeout_s)`
  — the importable dispatcher. `node` is a **required, named** argument.
  Spec written to `<root>/queue/pending/<job_id>/spec.json` is exactly
  `{job_id, run_id, node, argv, env, timeout_s, submitted_at}`. Directory
  layout IS the state (pending/claimed/done + `results/<run_id>/<node>/<job_id>/result.json`).
- `FleetJobsDispatcher.wait / job_state` — terminal states are
  `{done, runner-failed, lost, done-noresult}`; "lost" is declared by
  claim-age (job timeout + 600s grace), never by silence.
- Operator CLI `tools/fleet-jobs-dispatch.py : cmd_submit` — `--nodes`
  takes an explicit comma list or `all` (fan-out of the *same* argv to
  every healthy node — the suite-gate shard pattern). It is the only
  submitter that writes the optional free-form `spec["meta"]` dict;
  the runner ignores `meta`. `meta` is an existing, unused extension
  point.
- Server `tools/fleet-jobs-server.py : Handler.do_GET/do_POST` — bound
  to 10.50.0.1:8801, token auth. Jobs are **addressed**: `GET /list/<node>`
  returns only pending jobs whose `spec.node == <node>`; `POST /claim/<job>`
  refuses a claim from any other node. Endpoints: /health, /list, /claim,
  /fetch, /result, /fail, /seen, /telemetry, /fleet. **There is no
  cancel endpoint and no unaddressed ("any node") queue.**
- Runner `tools/fleet-job-runner.py : main / run_job` — runs on each
  node as the unprivileged `node` user. **Strictly serial: one job at
  a time**, claims the oldest job addressed to it, runs argv in a
  per-job scratch dir, killpg's the process group **only** on timeout.
  No priority, no preemption, no concurrency slot.

### Placement
- `freetalon/orchestrator/claws/fleet.py : choose_node(census, healthy, min_cores, min_ram_mib, require_gpu)`
  — the only placement logic. Single node only. Eligible = healthy
  runner (seen ≤120s) + census floors; winner = lowest live
  load-per-core. Projects already declare needs, never names — this is
  the seam every shape below extends.
- **Placement load data is stale by construction**: `choose_node` reads
  `metrics.cpu_load` from `nodes.json`, a census snapshot (current
  file's metrics are timestamped 2026-12-13). The live signal exists
  but is never read by placement: the runner's telemetry thread
  (`fleet-job-runner.py : _read_counters / _telemetry_loop`, 30s
  cadence) POSTs cpu jiffies, mem, load1, disk, net, and `gpu_pct` to
  the server, which derives `cpu_busy_pct`, `mem_avail_pct`, rates
  (`fleet-jobs-server.py : _store_telemetry`) into `telemetry.json` /
  `GET /fleet`. At design time the fleet read cpu_busy_pct 0.2–3.4% —
  the idle capacity QUEUE O targets is real and already measured;
  placement just can't see it.
- `require_gpu` is **unsatisfiable today**: no census entry carries a
  `gpu` key, so a GPU requirement fails placement by name
  (`tests/test_fleet_claw.py : test_gpu_requirement_fails_by_name_until_advertised`).
  The fail-by-name behaviour is the correct contract and is kept.

### Census
- `tools/fleet-jobs-dispatch.py : cmd_census` — builds `nodes.json`
  from pairing state + ARP identity + an SSH probe of exactly three
  things: `nproc`, `free -m`, venv presence. **No accelerator, device,
  temperature, or link probe.** Census fields today: cores, ram_mib,
  has_venv, ip, mac/wire_mac, machine_id, bundle/console versions,
  metrics snapshot.
- `fleet-jobs/topology.json` (built by `tools/fleet-topology-gen.py`)
  already models links: today only the two DAC-100G links
  (9c00↔seeker7, 9c2c↔seeker7, `kind: dac-100g, mbps: 100000`); all
  other node pairs are switch-star through the hub; ccb0/cdb1 listed
  `unprobed`. Pair placement has real adjacency data to read — thin,
  but literal.

### The three target capabilities, as they exist right now
- **(a) Browser tooling**: the capability exists in the repo but **not
  on any fleet node**. `claw_browser.py` + `Dockerfile.claw-browser`
  are a working Playwright/Chromium HTTP command server
  (`POST /command`: navigate/click/type/screenshot/evaluate…) managed
  on seeker7 by `ClawOrchestrator.spawn_browser_claw()`. Probe of
  freetalon-8abf (2026-12-22, read-only): no docker, no chromium
  binary, `import playwright` fails in the node venv, no
  ms-playwright cache. A `caps: ["browser"]` declaration today would
  be a schema conjuring a capability — **gap, build first** (§5).
- **(b) LLM-serving nodes**: the inference pool is seeker7 + 9c00 +
  9c2c (llama.cpp RPC trio; seeker7 additionally runs Ollama). 9c00
  and 9c2c **are already channel runners** — they accept addressed
  jobs today, with zero protection: a channel job and the RPC worker
  contend unmanaged, and the runner will run a job at full tilt next
  to inference. seeker7 itself is **not** a runner (it hosts the
  server) — its leftover CPU is invisible to the channel. Donation
  therefore needs a *class* mechanism (§3b), not new membership,
  plus one new runner instance if seeker7's CPU is ever to donate.
- **(c) Accelerators**: exactly one real device exists in the fleet —
  freetalon-9c42's AMD GPU (/dev/kfd present, renderD128/129, runner
  telemetry already reads its `gpu_busy_percent`; bundle
  `2026.12.13-gpu6`). Probes of 8abf and 9c42 found **no TPU/NPU
  device anywhere** (no /dev/apex*, /dev/hailo*; 8abf has only its
  iGPU render node, no /dev/kfd). `freetalon/hardware.py` detects
  GPUs host-locally (nvidia-smi / cupy) and is not wired to the
  census. So (c) is: one real GPU shape today, TPU/NPU shapes are
  forward-looking declarations that must fail by name until hardware
  + census advertisement exist.

### Cancellation, as it exists
There is none. The only ways a job ends early are its own timeout
(runner killpg) and the dispatcher's lost-declaration. Any pair or
spare-cycle semantics that need to stop a running job need a cancel
path built (§4) — this is a shared prerequisite, not per-shape work.

---

## 2. Declaration shapes (schema additions)

All shapes are **optional spec fields with today's behaviour as the
default**. A job that declares none of them is byte-identical to a
2026-12-13 slice-1 job. Declarations live in the spec via
`FleetJobsDispatcher.submit(..., placement=...)` /
`FleetClaw` config keys of the same names (the claw is where projects
declare; the CLI gains matching flags). Unknown or unsatisfiable
declarations fail placement **by name**, per the existing
`FleetPlacementError` contract.

### 2a. Group / pair placement — for agent tooling

```json
"placement": {
  "kind": "group",
  "members": 2,
  "distinct_nodes": true,
  "member_req": {"min_cores": 4, "min_ram_mib": 8192, "caps": ["browser"]},
  "link": {"min_mbps": 1000},
  "roles": ["driver", "browser"]
}
```

Semantics against existing code:
- Placement stays **submitter-side** (in `choose_node`'s family):
  a new `choose_group(census, healthy, telemetry, member_req, members, link)`
  picks N distinct healthy nodes satisfying `member_req`, preferring
  pairs joined by a `topology.json` link ≥ `min_mbps`, then lowest
  summed load-per-core. Server addressing is untouched — each member
  is submitted as an ordinary addressed job via the existing
  `submit()`. This is deliberate: the server's addressed-claim
  contract is load-bearing for the suite gate and does not change in
  slice 1 of any shape.
- Members share a run: same `run_id`, plus `spec["meta"] =
  {"group_id": ..., "role": roles[i], "members": N}` (the CLI's
  existing `meta` extension point, promoted to a dispatcher
  parameter). The runner needs **no change** for rendezvous: member
  argv receives `FLEET_GROUP_ID`, `FLEET_GROUP_ROLE`,
  `FLEET_GROUP_PEERS` (comma-joined `role=name:ip` from the census)
  in `env` — the runner already merges spec env verbatim and already
  sets `FLEET_JOB_ID / FLEET_JOB_NODE / FLEET_JOB_WORKDIR`.
- The browser pair concretely: role `browser` runs the claw command
  server as its argv (once the capability is built, §5); role
  `driver` runs the agent's Playwright client pointed at
  `http://<browser-peer-ip>:8080/command` — `claw_browser.py`'s
  existing endpoint, over the fleet LAN. The pair is two ordinary
  jobs; the *pairing* is placement + env, nothing else.
- Atomicity is **placement-time, not claim-time**: both members are
  chosen before either is submitted. If one member ends
  lost/runner-failed, the group is failed by name and its siblings
  are cancelled (§4). Claim-time atomicity (all members claim or
  none) is explicitly deferred — addressed submission makes the
  race window one poll interval (10s) and the failure is named,
  not silent.
- `distinct_nodes: true` is mandatory, not a default nicety: the
  runner is serial per node, so two members on one node would
  silently serialize — the exact failure the pair exists to avoid.

### 2b. Spare cycles — donated capacity on busy-by-design nodes

```json
"placement": {"kind": "single", "class": "spare",
              "spare": {"max_load_per_core": 0.5, "yield": "kill",
                        "min_window_s": 300}},
"node_policy" (census, per node): "firm" | "spare-only" | "none"
```

Semantics against existing code:
- `class: "firm"` is today's behaviour and remains the default.
  A `spare` job is eligible only on nodes whose **live telemetry**
  (not census snapshot) shows load-per-core below
  `max_load_per_core`, sustained — placement reads `telemetry.json`
  / `GET /fleet`, which the server already maintains at 30s
  cadence. This is the change that also fixes stale-load placement
  for firm jobs; spare is where it lands first because spare is
  where a stale read does damage.
- **Yield is runner-local.** The runner already owns the killpg
  path (timeout) and already samples its own counters for
  telemetry. A spare job's runner checks local load1/cores every
  telemetry interval while the job runs; if load exceeds the
  declared ceiling for two consecutive checks, it killpg's the job
  and posts result.json with `state: "done", exit_code: null,
  "yielded": true` added to the existing result shape (additive
  field; `job_state` already treats any result.json as done).
  No server change, no new endpoint: the runner can always kill
  its own child.
- **Donor policy is a census property, not a job property.** 9c00
  and 9c2c are marked `spare-only` (they take spare jobs and suite
  shards explicitly addressed as firm by the operator CLI — policy
  binds claw placement, not the operator's named-node CLI, matching
  how the gate already works). 792b is `none` until its cooling is
  resolved (standing near-idle-only rule; a placement layer that
  can route *more* work to the hot node by default is a regression).
  Inference load on pool nodes is proxied by cpu_busy_pct + the
  pool's known behaviour (RPC workers are RAM/KV-bound, CPU-light);
  if that proxy ever proves wrong, the honest signal to add is the
  pool server's own queue depth in the runner's telemetry payload —
  named here as a follow-up measurement, not assumed.
- Preemption honesty: `yield: "kill"` is the only mode v1 offers.
  Checkpoint/resume is a property of the job's argv, not the
  channel; jobs that can checkpoint declare it in their own
  contract and treat a yield as a shard boundary (the suite gate
  already works this way — a lost shard is re-runnable, not fatal).

### 2c. Opportunistic accelerators

```json
"placement": {"kind": "single",
              "accelerator": {"kind": "gpu", "mode": "opportunistic",
                              "fallback": "cpu"}}
```

Semantics against existing code:
- Generalizes the existing boolean: `require_gpu: true` becomes
  `accelerator: {kind: "gpu", mode: "required"}` with identical
  fail-by-name semantics. `mode: "opportunistic"` places on a
  healthy node advertising the device when one is idle, else on a
  CPU node, and **tells the job which it got**: runner env gains
  `FLEET_ACCEL` (`gpu:amd-kfd`, `gpu:nvidia`, `tpu:coral`,
  `npu:hailo`, or `none`). A job that declares opportunistic is
  making a contract promise: its argv branches on `FLEET_ACCEL`.
  The channel never silently runs an accelerator job on CPU under
  `required`, and never pretends a CPU fallback was an accelerator
  under `opportunistic` — the env var is the receipt.
- Advertisement is the gate. Census gains `devices: [...]` per
  node, produced by extending the **runner's** existing counter
  probe (`_read_counters` already globs `/sys/class/drm/card*/…gpu_busy_percent`)
  to enumerate device nodes — /dev/kfd, /dev/dri/renderD*, /dev/apex*,
  /dev/hailo*, nvidia-smi presence — reported in the telemetry
  payload and folded into `nodes.json` by `cmd_census`. Until a
  device is advertised, `kind: "tpu"` fails placement by name,
  exactly as `require_gpu` does today. Today that means: `gpu` is
  real on 9c42 only; `tpu`/`npu` are declared shapes with zero
  satisfiers — correct, named, and ready the day hardware lands.

---

## 3. Endpoints + schema = the contract surface

- **Endpoints (existing, unchanged)**: dispatcher library
  (`submit/wait/job_state`), server HTTP API, `GET /fleet`.
  One addition proposed in §4 (cancel). Nothing else in the wire
  protocol changes; the runner changes are local (env passthrough
  already exists; yield loop and device enumeration are node-side).
- **Schema (additions, all optional)**: `spec.placement{kind,class,
  members,distinct_nodes,member_req,link,roles,spare,accelerator}`,
  `spec.meta{group_id,role,members}`, census `devices[]` +
  `node_policy`, result `yielded` flag, runner env
  `FLEET_GROUP_* / FLEET_ACCEL`. Every addition defaults to today's
  behaviour, so the suite gate, confirmation lanes, and finance
  batches running on the current contract are untouched until a
  project opts in.

## 4. Cancellation (shared prerequisite)

Pairs and spare jobs both need to stop work that is already
running. Build once, in the channel:

- `POST /cancel/<jobid>` (server): pending → move to done with a
  synthesized result.json `state: "cancelled"` (the /fail path is
  the template — it already synthesizes result.json server-side);
  claimed → write `cancel.flag` into the claimed dir.
- Runner: the `run_job` wait loop polls for `cancel.flag` in its
  job dir each second (it must fetch the flag via a lightweight
  `GET /cancelled/<jobid>` since the claimed dir lives on seeker7 —
  one new read endpoint, or the flag rides the response to a
  heartbeat POST; the read endpoint is simpler and honest).
  On flag: killpg (existing path), post result with
  `"cancelled": true`.
- Dispatcher: `cancelled` joins `TERMINAL_STATES`; `FleetClaw`
  cancels group siblings when any member reaches a terminal
  failure, and a spare job's submitter can cancel on its own
  deadline instead of waiting out `wait()`.
- Until this lands, the honest statement is: **the channel cannot
  cancel anything**, and any design that assumes it can is fiction.

## 5. Capability gaps — build before the schema may declare them

1. **Browser runtime on nodes** (blocks §2a's headline use).
   Nodes have no docker, no Chromium, no Playwright. Build: ship
   the claw runtime in the node bundle — Playwright + Chromium
   into the node venv (or a standalone claw dir beside it) so
   `claw_browser.py` runs as a job argv; advertise `caps:
   ["browser"]` in the census only on nodes where a smoke
   (headless screenshot of a local page) has passed. Two 16GB
   minis pairing for one agent is realistic *after* this; before
   it, `caps: ["browser"]` must fail placement by name.
2. **Live-load placement** (blocks §2b; improves everything).
   `choose_node` reads a 9-day-old census snapshot for load.
   Build: dispatcher/claw read `telemetry.json` (or `GET /fleet`)
   and merge live `cpu_busy_pct / mem_avail_pct / gpu_pct` over
   the census floors. Small, and it is slice 1 (§6).
3. **Cancel path** (§4) — blocks pair failure semantics and any
   preemption story stronger than runner-local yield.
4. **Device census** (blocks §2c beyond 9c42's GPU). Runner
   enumeration + census fold-in, per §2c.
5. **seeker7 as a donor** (optional, later): seeker7 hosts the
   server and is not a runner; donating its spare CPU means
   running a runner instance on the server host against its own
   HTTP API. Possible with existing code (BASE is env-configurable)
   but deliberately out of slice 1 — seeker7 is the fast iteration
   lane and its contention profile is Pat-visible.
6. **Census identity drift** (pre-existing, noted not designed
   around): nodes.json carries ccb0 at 10.50.0.151 while DHCP has
   moved it (.152 per keeper records; an SSH probe to the census
   address failed host-key verification during this design pass).
   Placement-by-name through the server is insulated (runners poll
   the server; the server never dials nodes), but `cmd_census`
   rebuilds and `fleet-jobs-start.sh` runner revival both consume
   census IPs and inherit the drift. Group placement, which reads
   census IPs for `FLEET_GROUP_PEERS`, inherits it too — peers
   should be resolved from the server's seen/telemetry identity,
   not the census snapshot, when slice 2 is built.

## 6. The smallest first build slice

**Slice 1 — spare-class single jobs on live telemetry.**
Scope, in order:
1. `fleet_jobs.py`: dispatcher loads `telemetry.json` alongside
   the census; `claws/fleet.py : choose_node` takes live
   cpu_busy/mem_avail when fresher than the census metrics
   (telemetry age ≤90s wins; otherwise census, as today).
2. Spec/placement: `class: "spare"` + `spare.max_load_per_core`
   through `FleetClaw` config and `submit()`; spare jobs are
   eligible only where live load-per-core < ceiling and census
   `node_policy != "none"`.
3. Runner: pre-claim load check for spare jobs (skip claim while
   local load1/cores ≥ ceiling — the job stays pending for a
   cooler node or a cooler minute; store-and-forward already
   tolerates this) + in-job yield loop (§2b) posting
   `yielded: true`.
4. Census: `node_policy` field; 9c00/9c2c = `spare-only`,
   792b = `none`, all others `firm`.
5. Tests beside the existing ones (`tests/test_fleet_claw.py`):
   spare ineligible on hot telemetry, eligible on cool; yield
   produces a done result with the flag; firm jobs byte-identical
   specs to today.

Why this slice first: every mechanism it touches already exists
(telemetry pipeline, killpg, claim loop, choose_node); it needs
**no server change, no new endpoint, no node capability build**;
and it immediately converts the pool trio's idle CPU (telemetry:
≤3.4% busy fleet-wide at design time) into usable, safe capacity.
Pairs (§2a) are slice 2, gated on gap 1 (browser runtime) and
§4 (cancel). Accelerators (§2c) are slice 3, gated on gap 4 —
with 9c42's GPU as the one live satisfier to prove advertisement
against.

**Measured against, on the live channel** (pre-registered, n from
real work, not synthetic load):
- Workload: the QUEUE P confirmation-lane CPU workload (suite-gate
  shards / CPU-served run) submitted twice at the same HEAD —
  once firm (today's path), once spare across the donor set.
- Pass numbers: (i) spare run completes, wall ≤ 1.7× the firm
  wall (Pat's ~60% frame, inverted: completing at ≥60% of firm
  speed over recycled capacity is the win condition); (ii) pool
  interference: s22 decode rate on the pool during the spare run
  ≥ 90% of its no-spare-run baseline (the 1.77 tok/s pooled
  figure is the reference class); (iii) yield correctness: a
  firm job landing on a donor mid-spare-run yields the spare job
  within 2 telemetry intervals (≤60s), and the yielded job's
  result carries the flag — zero silent kills; (iv) zero firm-job
  regressions: suite-gate shard results identical under both
  classes.
- Failure of any of (ii)–(iv) fails the slice regardless of (i):
  recycled capacity that taxes the primary workload is not
  capacity, it's contention with better marketing.

## 7. What this design deliberately does not do

- No server-side scheduler / any-node queue: placement stays
  submitter-side until group claim atomicity is actually needed
  and measured, per the ceremony rule (schema-conformance over
  proving each timber).
- No checkpoint/resume protocol in the channel: jobs own their
  resumability; the channel owns placement, yield, and truth.
- No TPU/NPU runtime work: no hardware exists. The shape is
  declared so the day a device is plugged in, census
  advertisement is the only missing piece.
- No change to the suite-gate / finance / confirmation contracts:
  they keep submitting firm, named-or-placed as today, until
  they opt into a shape.
