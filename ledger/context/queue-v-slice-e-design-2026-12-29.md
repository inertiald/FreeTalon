# QUEUE V Slice E — NODE-RUN LLM TEST — design + scoping pass

Date: 2026-12-29 (PT). Slice type: DESIGN + SCOPING ONLY. No product
code was built, no job was submitted, no commit was made, no GPU LLM
was loaded, no test draw was run in this slice. The hosted advisory
processes on seeker7 (Runner.Worker pid 2535658 and
`python -m unittest discover` pid 2536068, both since 09:03 PT) were
observed with `ps` at run start and left alone throughout. GPU at
probe: 0 %, 47 °C, 43.01 W (resident pool only — not used by this
slice beyond read-only `/health`, `/props`, `/slots` GETs).

Grounding, in the order it was read: TRACKER.md QUEUE item V for
Slice E's exact wording (quoted in the dispatch brief and re-read in
TRACKER.md this run); the landed repo at origin/main
**1c488ecef4dc56c3716a34dcdd0bcb2bea491beb** (verified this run:
seeker7 checkout HEAD == 1c488ec, "QUEUE V Slice C C4: dynamic
concurrency budget derating"; Slices A, B, C, D complete) —
`freetalon/orchestrator/fleet_jobs.py` (2,881 lines),
`freetalon/orchestrator/claws/fleet.py` (900 lines),
`freetalon/orchestrator/tool_loop.py`,
`freetalon/orchestrator/intake.py`; the standalone operator mirrors
on seeker7 — `freetalon-workspace/tools/fleet-job-runner.py`,
`fleet-jobs-server.py`, `fleet-jobs-dispatch.py`; the Slice C design
report (`stewbert/tracking/queue-v-slice-c-design-2026-12-29.md`,
§"Explicitly NOT scoped in Slice C" naming Slice E out of scope);
the Slice A prior-art report
(`queue-v-slice-a-prior-art-2026-12-27.md`); the pool-transport build
report (`queue-v-pool-transport-build-2026-12-28.md`, OpenAI transport
landed as e0eca17); the leg-2 launch + run-launch reports
(`queue-v-pool-leg2-launch-2026-12-28.md`,
`queue-v-pool-leg2-run-launch-2026-12-28.md`); and the leg-2 raw
result records themselves
(`tools/heldout/results/c-e0eca17d-run{154,155,156,157}.json`, read
in full this run — §2.3).

Slice E's bar, verbatim in substance from TRACKER QUEUE V (Pat):
"If you can get two or four nodes to run one test while seeker runs
five, I'm calling it success in the direction of node runs." The test
runs against the RPC pool (seeker7 + 9c00 + 9c2c, s22, ctx 131,072,
~1.8 tok/s), not Ollama.

---

## 1. What exists today at 1c488ec (grep-verified this run)

1. **The channel runs independent single-node jobs; a run_id is the
   only grouping.** `FleetJobsDispatcher.submit()`
   (`fleet_jobs.py:2126`) submits ONE job per call:
   `{job_id, run_id, node, argv, env, timeout_s, …}`, job_id =
   `<run_id>--<node|pool>--<idx>`. The operator CLI
   (`fleet-jobs-dispatch.py:971` `submit --run ID --nodes a,b,c`)
   loops submit once per node under one run_id. There is no group,
   barrier, shard, or cooperative symbol in `fleet_jobs.py` or
   `claws/fleet.py`: grep for
   `group_id|barrier|shard|fan-in|cooperat|job_group` over both files
   returned ZERO hits (the single `group` hit in fleet_jobs.py is
   unrelated prose).
2. **Fan-in collection exists, fan-in verdict does not.**
   `FleetJobsDispatcher.wait()` (`fleet_jobs.py:2633`) blocks until
   every job in a run_id is terminal and returns
   `{states, results, lost, infra_dead, timed_out}`. Nothing
   downstream turns N per-job results into ONE test verdict.
   `freetalon/screening/results_collection.py` can dedupe/merge
   screening records keyed by (host, task, head, run_index) — but it
   is a seeker7-side screening tool, not wired to fleet results.
3. **Placement machinery Slice E inherits is complete.** Slice C
   landed `placement_score` (`fleet_jobs.py:782`),
   `compute_routing` (:991), `steering_refusal` (:1053),
   `queue_timeout_for` (:60), `derated_budget` /
   `SlotDerateTracker` (:460/:476), queueing/refusal (C3) and dynamic
   derating (C4, HEAD commit). Addressed jobs (node named at submit)
   bypass pool pull entirely — distinct-node shard assignment is
   expressible TODAY by submitting one addressed job per node.
4. **The runner executes a generic argv and nothing else.**
   `fleet-job-runner.py:1068` `run_job()`: fetch inputs.tar.gz,
   extract to scratch, `subprocess.Popen(run_argv, timeout=timeout_s)`
   (:1171-1177), POST result. Job timeout default is 3,600 s
   (`fleet_jobs.py:2134`; CLI `--timeout` default 3600,
   dispatch.py:977). Lease + heartbeat (Slice A) keep a long claim
   alive; `wait()` default timeout is 7,200 s (:2637).
5. **The pool transport exists and is landed.** e0eca17:
   `ToolLoopRunner._openai_chat` (`tool_loop.py:3718`) POSTs
   `{base}/v1/chat/completions`; backend selected in `__init__`
   (:3313) from `LLMSettings.from_env()`; `ToolLoopConfig.for_num_ctx`
   (:312) carries the 131,072 pool profile. This is NOT a gap.
6. **The pool is reachable only from seeker7 itself — verified
   live.** pool-llama.service (MainPID 853564, running since
   2026-12-26) launches llama-server with `--host 127.0.0.1
   --port 8081`. From node freetalon-9c00 this run:
   `curl http://10.50.0.1:8081/health` → NO_ROUTE (connection
   failure), `curl http://127.0.0.1:8081/health` → NO_LOCAL_8081.
   `fleet-jobs-server.py` contains no proxy/forward/8081 code
   (grep: zero hits). No fleet node can address the pool API today.
7. **Pool concurrency shape — verified live.** `GET /props`:
   `total_slots: 4`, model bms2-s22, n_ctx 131,072. `GET /slots`:
   4 slots, each reporting n_ctx 131,072. Four is the hard ceiling
   on simultaneous pool generations, shared by every client.
8. **The exam payload is seeker7-local machinery, not channel
   cargo.** `tools/heldout/exam_c.py` (72 lines, workspace-only, not
   in the repo and not in any node bundle) calls
   `prepare_worktree()` (`_heldout_common.py:186`), which
   `git clone`s `CLONE_SOURCE` — a seeker7 local path
   (`_heldout_common.py:33-38`, env `FREETALON_CLONE_SOURCE`) — and
   runs `CLONE_SOURCE/.venv/bin/python` (:40). The heldout
   contracts, task dirs, and critic.env all live under
   `tools/heldout/` on seeker7. A fleet node has none of these paths.
9. **Node policies already encode the thermal guards.** Live census
   (`fleet-jobs/nodes.json`, read this run): 792b policy `none`
   (takes no jobs), 9c00 and 9c2c policy `spare-only`, the other
   seven nodes `firm`. Slice A's temperature ceiling (Package-only,
   85 °C pause) and Slice C's derating bind every job the channel
   runs, including any Slice E job.

## 2. The 900-second problem, priced from raw records

2.1 **The timeout stack, as coded.** Per-LLM-request timeout:
`intake.py:31` `_DEFAULT_TIMEOUT_SECONDS = 900.0`, overridable by
`FREETALON_LLM_TIMEOUT_SECONDS` (the leg-2 driver set exactly 900).
`_openai_chat` passes `settings.timeout_seconds` to the POST
(`tool_loop.py:3737`); intake's post helper re-issues a timed-out
call once on the identical payload (`intake.py:331-355`). Above
that sit: tool-loop `MAX_TURNS = 60` (`tool_loop.py:64`),
`RUN_COMMAND_TIMEOUT = 120` s per tool command (:90), fleet job
`timeout_s` (default 3,600), and `wait()` (default 7,200).

2.2 **What 900 s buys at pool pace.** Leg 1 measured pool generation
at 1.927-1.984 tok/s single-stream. A 900 s request window therefore
admits at most ~1,750 generated tokens, MINUS prefill of the prompt
itself (leg-2 peak request estimates reached 13,611-17,126 tokens;
leg 1 measured long-prompt prefill at ~8.73 tok/s prompt-side on the
small probe and far slower in the rotation's growing contexts).
Any single turn whose prefill + generation exceeds that budget dies
at exactly 900.0 s, and the machinery's one re-issue spends a second
900 s producing the same death.

2.3 **Leg 2's terminal state, from the result records (not the
launch report).** All four draws (154-157, e0eca17, run sequentially
ON SEEKER7 against the pool) ended `plan_status: "error"`,
`model_terminal: "error"`, with
`terminal_detail: "transport error: LLM request timed out after
900s: http://127.0.0.1:8081/v1/chat/completions"` — at turns 9, 9, 5
and 5 of 60. Wall times: 3,366.9 / 3,484.8 / 2,973.9 / 2,973.4 s.
Score in every record: 0 passed of 1 (the single "test" is a loader
error for the module the loop never wrote). Process exit was 0 for
all four — exit code is not the verdict; the records are.
**Completions: 0/4.** The brief's "terminal 0/4 pre-fix" phrasing is
corrected here: these records ARE the post-fix (e0eca17) run; the
transport fix made the calls reach the pool, and the 900 s
per-request ceiling is what killed every draw. No full rotation has
completed against the pool at any HEAD.

2.4 **Concurrency makes it worse, arithmetically.** Slice E runs
2-4 clients against 4 slots with continuous batching (§3). The
pool's aggregate generation is bounded by the same RPC fabric and
the 8,1,1 tensor split; per-stream rate falls as slots fill. A
timeout priced for one stream (~1.96 tok/s) is mispriced by up to
the concurrency factor for four. Slice E must therefore price the
timeout PER CONCURRENT STREAM (E4 below), not reuse 900.

## 3. Prior art (read this run; named sources)

1. **pytest-xdist scheduling** (pytest-dev/pytest-xdist docs /
   scheduler sources, via search this run): one suite is sharded by
   handing the next pending test to the next free worker (`--dist
   load`), by scope/file groups when tests share state
   (`loadscope`/`loadfile`/`loadgroup`), or by work-stealing when
   durations are uneven (`worksteal`). Workers are isolated
   processes; results stream back to one controller that merges
   them. Lesson for E: shard at the coarsest independent unit (one
   exam draw per node — draws share no state), never split one
   draw's turns across nodes; merge centrally, once.
2. **SWE-bench harness** (swebench.com harness reference, read this
   run): evaluation is fanned out by `--max_workers` /
   `--instance_ids` under one `--run_id`; each instance writes its
   own `report.json` + `test_output.txt` under
   `logs/evaluation/<run_id>/<model>/<instance_id>/`, and a single
   `results.json` aggregates the run. Result caching is keyed by
   (run_id, instance_id) — a re-draw needs a new run_id. Lesson
   for E: per-shard result files first, one aggregate verdict
   second, both as files; a shard's identity is (run_id, run_index),
   exactly the key `results_collection.py` already uses.
3. **llama.cpp llama-server slots** (llama.cpp server
   documentation and slot/concurrency write-ups, via search this
   run; cross-checked against the live `/props` + `/slots` reads in
   §1.7): `-np` slots are the concurrency unit; continuous batching
   (default on) interleaves tokens from all busy slots in one
   decode pass, so aggregate throughput rises sub-linearly while
   per-request latency degrades roughly with occupancy; total
   context is a shared budget across slots unless unified KV is in
   play (live `/slots` here reports 131,072 per slot — the current
   rig's shape — but the DECODE budget is still one server).
   Lesson for E: cap concurrent exam clients at the slot count (4),
   expect per-stream slowdown, and measure it rather than assuming
   4× speedup — the success claim is cooperative completion, not
   linear scaling.

## 4. Gaps between today and Pat's bar (numbered)

1. Pool API unreachable from every fleet node: llama-server binds 127.0.0.1:8081 only; no proxy, tunnel, or fleet-interface bind exists (verified live from 9c00, §1.6).
2. No node-runnable exam payload: exam_c.py + _heldout_* + contracts + critic.env live only in seeker7's workspace; prepare_worktree clones a seeker7-local CLONE_SOURCE and its .venv (§1.8).
3. No cooperative group semantics in the channel: no shard assignment, distinct-node guarantee, start coordination, or group identity beyond a shared run_id string (§1.1).
4. No fan-in verdict: wait() collects per-job results but nothing merges N shard records into ONE test verdict; results_collection.py is not wired to fleet results (§1.2).
5. The 900 s per-request LLM timeout is mispriced for pool pace and kills every pool draw at turn 5-9 (0/4 leg-2 completions, §2.3); it is not scaled by concurrency, prompt size, or per-turn token cap.
6. Timeout stack above the LLM call is too small for a cooperative pool run: job timeout_s default 3,600 s and wait() default 7,200 s vs a single sequential draw's measured ~3,000-3,500 s wall before dying early — a surviving 60-turn draw, or a requeued shard, exceeds both defaults.
7. No declared concurrency budget against the pool's 4 slots: nothing stops exam clients + any other pool consumer from oversubscribing slots and silently degrading every stream into the 900 s wall.
8. Executor/RPC role collision is unmanaged: 9c00 and 9c2c are both pool RPC backends and fleet nodes; running exam clients on them contends with the rpc-server work the pool itself depends on, and no policy states which nodes execute vs serve.
9. No live-proof shape exists for a node-run test: no defined evidence set (per-node result files, pool slot traces, confirmation-lane overlap proof) by which "2-4 nodes ran ONE test while seeker7 ran five" could be verified after the fact.

## 5. Build slices (B/C style; each ~200-400 lines incl. tests)

**E1 — Pool reachability for fleet clients (FIRST SLICE — next
dispatch).** Add an authenticated pool proxy to the fleet-jobs
server: `/pool/<path>` on 10.50.0.1:8801, gated by the existing
jobs.token, forwarding only `/v1/chat/completions`, `/health`,
`/props`, `/slots` to 127.0.0.1:8081, streaming-safe, with a
per-request ceiling inherited from the caller. ~200-300 lines in
`fleet-jobs-server.py` + its repo twin surface + stub-server tests.
Rejected alternative, named: rebinding llama-server to 10.50.0.1 —
llama-server has no auth of its own, a rebind restarts the pool
(GPU/serving disruption, keeper-coordinated), and it publishes an
unauthenticated LLM endpoint to the whole fleet VLAN; the proxy
reuses the channel's existing token and changes no serving state.
Exit proof: from a firm node, `curl` via the proxy returns pool
`/health` ok and one ≤16-token completion (a health/smoke probe,
not a test draw; scheduled when the keeper's lane rules allow —
E1's build and unit tests need no pool traffic at all).

**E2 — Node-runnable tool-loop exam payload.** A repo entry point
(e.g. `scripts/fleet_exam_toolloop.py`, ~300-400 lines + tests)
that a channel job can run on any firm node: takes `--head`,
`--run-index`, `--task c`, `--pool-base` (the E1 proxy URL); builds
its worktree from the node's OWN FreeTalon checkout at the named
HEAD (no CLONE_SOURCE, no seeker7 paths); carries the task contract
+ goal in the job's inputs.tar.gz; constructs ToolLoopRunner with
the openai_compatible pool profile (transport already landed,
§1.5); writes ONE result record in the exact exam JSON shape
(task/head/run_index/plan_status/score/tool_loop) as its job result.
The seeker7 heldout harness is the reference implementation, read
and mirrored — not imported (it is workspace code, nodes never see
it).

**E3 — Cooperative group orchestration + fan-in verdict.**
~250-350 lines: a group submit helper (dispatcher CLI + repo twin)
that takes a run_id, a shard list (distinct run-indices), and a
node count 2-4, and submits one ADDRESSED job per shard to
distinct firm nodes (placement via `placement_score`, §1.3);
`retryable: false` on exam shards — a lost shard is a named hole,
never a silent re-draw (SWE-bench's run_id/instance caching lesson,
§3.2). A collector that waits the run, pulls each shard's result
record out of the fleet results tree, runs it through
`results_collection.py`'s (host, task, head, run_index) dedupe, and
writes ONE group verdict file: shards expected / received / lost,
per-shard plan_status, aggregate completions, and the overlap
evidence pointers. Group states: COMPLETE (all shards terminal with
records), INCOMPLETE (any shard lost/missing — stated, not
softened).

**E4 — Pool-paced timeout + concurrency profile.** ~200-300 lines:
a named pool-concurrency profile for exam jobs that prices every
layer in §2.1 from measured pool rates, not defaults: per-request
`FREETALON_LLM_TIMEOUT_SECONDS` scaled to the declared concurrency
(starting point for the live proof: 3,600 s at 4 concurrent streams
— 900 s × the slot-sharing factor — to be re-priced from E1/E2
smoke timings before E5); a per-turn generation cap so one turn
cannot consume the whole window; job `timeout_s` and `wait()`
timeout declared explicitly on the group (starting point: job
14,400 s, wait 18,000 s — a full 60-turn draw at shared-slot pace
with headroom, vs the 3,600/7,200 defaults in gap 6); a concurrency
declaration on the group spec so the channel refuses a fifth
simultaneous pool client (gap 7). Unit tests use a stub transport
dripping tokens at simulated pool pace — no live pool needed.

**E5 — Live proof run (execution slice, no new machinery).** The
§6 payload, run once, with the §7 evidence set collected and a
proof report written in the B/C report shape. Any machinery defect
found files to INTAKE; E5 does not fix in place.

Order: E1 → E2 → E3 → E4 → E5. (E3/E4 are independent of each
other once E2's result shape exists; E5 needs all four.)

## 6. Recommended payload test

**A tool-loop Task C rotation at the then-current origin/main HEAD,
sharded one draw per node across 4 firm nodes, indices 158-161**
(the next unused Task C pool indices after leg 2's 154-157; the
dispatch re-verifies unused-ness against `tools/heldout/results/`
before launch). Reasoning:

- It is ONE real test in the only sense the operation has ever
  counted: a rotation set under one run_id, one HEAD, one verdict —
  the same shape as rotations 150-153 (Ollama) and 154-157 (pool,
  seeker7-executed). Four nodes each execute one draw of it
  cooperatively; the fan-in verdict (E3) is the test's verdict.
- It has a priced baseline to gain against: leg 2's 0/4 completions,
  all dead on the 900 s ceiling (§2.3). Any completion is a banked
  gain stated against 0/4; a repeat 0/4 with the timeout re-priced
  (E4) is a clean, attributable negative, not an ambiguous one.
- H3 is closed and retired (h3-p1/h3-t1 retired 3/3, 0 completions
  in 6 draws) — its "turn" cannot come, and reviving it for E would
  spend the proof on a retired exam. Task B is a seeker7-GPU
  screening battery (17×6, Ollama-shaped drivers), not a pool test.
  Task C tool-loop is the only candidate that is simultaneously
  real, pool-shaped, and unretired.
- Executor nodes: four FIRM nodes that are NOT pool RPC backends
  (from the live census: 8abf, ccb0, 9e06, cdb1 are the first four
  firm non-RPC nodes in census order; final pick at dispatch from
  fresh census + telemetry). 9c00/9c2c serve (RPC) and do not also
  execute — gap 8 closed by assignment, and the proof then shows
  six nodes working one test: 2 serving, 4 executing.

## 7. Coordination + guards (binding on E1-E5)

- **One LLM load per box.** Node executors load NO local model:
  their only LLM access is the pool over the E1 proxy — compliant
  by construction, and E2's entry point must refuse an Ollama
  backend env outright. Seeker7's one load is the pool itself,
  already resident; E never stops, restarts, or reloads it (the
  exact opposite of the Ollama rotation drivers, which stop the
  pool). No Ollama load is started on any node.
- **Five confirmation lanes.** The E5 proof runs WHILE seeker7's
  QUEUE P confirmation lanes (fleet ×5 background suite shards) are
  in flight, per the Slice E text. These are CPU jobs — they take
  no pool slot and no GPU — but E5's dispatch is keeper-coordinated:
  the keeper confirms the five lanes are running, E5's group is
  submitted into the same window, and the proof report records the
  lanes' run_ids + states from the channel (files, not assertion).
  Confirmation lanes are cancellable background work; if one must
  yield, it yields — the E group never waits on them and they never
  gate it.
- **GPU discipline.** E1-E4 are CPU/code work: no GPU load, fans
  untouched, 300.00 W limit never changed (read-only check only).
  E5 adds no GPU load beyond the already-resident pool's own
  generation; pool GPU thermals follow the standing rig rules
  (pause ≥85 °C, absolute stop 90 °C).
- **Thermal / node policy.** 792b: policy `none` — the channel
  already refuses it jobs; E adds nothing and never addresses it.
  9c2c: `spare-only`, no sustained heat — RPC backend duty only in
  E, no executor job, no spare-class E job addressed to it. All E
  jobs carry the Slice A temperature ceiling + Slice C derating
  machinery unchanged.
- **Landing bar.** Every E code slice lands under the standing bar:
  fleet gate PASS + local clean-room PASS + local secrets clean;
  hosted advisory recorded, never gating. The finisher lands
  exactly the smoked commit where a smoke applies (rule 15).

## 8. Live-proof shape (E5 evidence, files-as-evidence)

The proof is a directory, not a paragraph. E5 collects:
(1) the group run manifest (`fleet-jobs/runs/<run_id>.json`) showing
4 addressed jobs on 4 distinct nodes under one run_id;
(2) four per-shard exam result records (exam JSON shape, §E2) from
the fleet results tree, one per node, each naming its node +
run_index 158-161 + the HEAD;
(3) the E3 group verdict file (COMPLETE or INCOMPLETE, counts);
(4) pool evidence spanning the run window: `/slots` snapshots at
start/mid/end showing ≥2 slots simultaneously processing with
distinct tasks, plus the pool server log lines for the run's
requests — proving the draws were served by the pool, not Ollama
(each shard record's transport target is the proxy/pool URL);
(5) the five confirmation lanes' run manifests + terminal states
overlapping the same wall-clock window;
(6) node telemetry for the 4 executors + 2 RPC nodes across the
window (temperatures vs ceilings). Success statement, if earned,
is exactly Pat's bar: N nodes (state the verified N, 2-4) ran ONE
test (one run_id, one verdict) while seeker7 ran five confirmation
lanes. Completions inside the test are reported separately from
the cooperative-execution claim — a COMPLETE group with 0/4 draw
completions still proves node-run execution and is reported as
exactly that, no more.

## 9. Explicitly NOT in Slice E

- No H3 revival, no new exam design, no Task B pool port.
- No pool restart, rebind, or serving change (E1 is a proxy in the
  jobs server; the llama-server command line is untouched).
- No Ollama involvement anywhere; no second LLM load on any box.
- No checkpoint/resume or live migration of a running draw
  (does not exist; a lost shard is a named hole, §E3).
- No node autoscaling/provisioning, no PDU work, no bundle-format
  change (payload ships via the existing inputs.tar.gz + node
  checkout).
- No changes to placement/routing/derating (Slice C machinery is
  consumed as-is).
- No claim of speedup: E measures cooperative completion and
  per-stream pool rates under sharing; linear scaling is neither
  promised nor required by Pat's bar.

## Verification footer

Raw records cited: git HEAD on seeker7 == origin/main 1c488ec
(this run); fleet_jobs.py 2,881 lines + claws/fleet.py 900 lines at
that commit, with symbol/line citations in §1 (submit :2126,
wait :2633, placement_score :782, compute_routing :991,
queue_timeout_for :60, derated_budget :460) and the zero-hit grep
for group/barrier/shard vocabulary over both files; tool_loop.py
(_openai_chat :3718, __init__ backend select :3313, for_num_ctx
:312, MAX_TURNS :64, RUN_COMMAND_TIMEOUT :90); intake.py
(_DEFAULT_TIMEOUT_SECONDS :31, re-issue :331-355);
fleet-job-runner.py (run_job :1068, Popen timeout :1171-1177);
fleet-jobs-dispatch.py (submit :971-982, --timeout default 3600);
fleet-jobs-server.py grep for proxy/8081 = zero hits;
pool-llama.service unit (MainPID 853564, --host 127.0.0.1
--port 8081, --rpc 10.99.0.14:50052,10.99.0.10:50052, -c 131072);
live probes this run: pool /health ok, /props total_slots=4,
/slots 4× n_ctx 131072; from node freetalon-9c00: 10.50.0.1:8081
NO_ROUTE, 127.0.0.1:8081 NO_LOCAL_8081; fleet-jobs/nodes.json
census (10 nodes; policies: 792b none, 9c00/9c2c spare-only, 7
firm); leg-2 result records c-e0eca17d-run{154,155,156,157}.json
read in full (plan_status error ×4, 900 s terminal_detail ×4,
turns 9/9/5/5, walls 3,366.9/3,484.8/2,973.9/2,973.4 s, score 0/1
×4); leg-2 driver log
logs/taskc-toolloop-rotation154-157-pool-2026-12-28.log (4 launches,
4 exit=0); prior reports: queue-v-slice-c-design-2026-12-29.md
(Slice E out-of-scope note), queue-v-slice-a-prior-art-2026-12-27.md,
queue-v-pool-transport-build-2026-12-28.md,
queue-v-pool-leg2-launch-2026-12-28.md,
queue-v-pool-leg2-run-launch-2026-12-28.md,
queue-v-pool-pricing-2026-12-27.md (leg-1 rates, via the leg-2
scoping report); heldout harness: tools/heldout/exam_c.py (72
lines), _heldout_common.py (prepare_worktree :186, CLONE_SOURCE
:33-38, VENV_PY :40). Prior art via web this run: pytest-xdist
scheduling documentation (load/loadscope/worksteal), SWE-bench
harness reference (swebench.com: run_evaluation, max_workers,
run_id, per-instance report.json + aggregate results.json),
llama.cpp llama-server slot/continuous-batching documentation
(-np slots, shared context budget, per-stream latency under
occupancy). Hosted advisory pids 2535658 / 2536068 observed at run
start and never touched. No job submitted, no code written, no GPU
load started in this slice. Log:
logs/queue-v-slice-e-design-2026-12-29.log.
This file ends with this footer.
