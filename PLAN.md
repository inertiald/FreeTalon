# FreeTalon — Plan

Living plan. Reconciled against verified `origin/main` at
`92ed21fb864382bab1c88180d50ce988fe198f81` (`2027-01-02`).
Owner: Pat. Working node: `seeker7` (RTX 3090, 24 GB).

Every claim below distinguishes **verified** shipped state from **unproven**
product criteria. When a capability is built in code or unit-tested but not
yet proven live end-to-end, it is marked unproven.

## 1. Goal

FreeTalon is a general autonomous operator, not a script runner. You give it a
goal and it plans the work, gathers data, runs tests, makes research bets,
trains models, measures what happened, and iterates — stopping for a human
only at irreversible steps.

Product purpose (unchanged): a local, self-hosted autonomous work hive on
the user's own hardware serving many verticals, with approval gates only
at irreversible cliff edges (publish, pay, flash, send).

North Star (2026-11-17): the finance example, taken all the way. FreeTalon
collects its own market data, applies real ML methods to it, develops a model,
and trades the real market for profit — paper first, real money only at the
human gate. Every other vertical is judged against the same bar: scary
capable on its own, stopped only at cliff edges (publish, pay, flash, send).

Expansion (2026-11-18): the daily-bar stack is a foundation, not the
destination — intraday trading is an eventual goal. The longer arc is
event-driven: incorporate mass disparate OSINT and find non-spurious
correlations among the spurious ones. Event alpha decays in minutes to
hours, so sector selection follows data-feed quality (faster, structured,
machine-readable feeds first). The filter is discipline: pre-registered
hypotheses, out-of-sample validation, false-discovery control, and a
plausible mechanism required before a correlation is tradeable.

Model development: a first learned-model candidate (trial #9 / T2 — a frozen
LightGBM model plus a train-only volatility-targeted exposure overlay)
validated against its pre-registered bar and has been paper-tracked since
2026-11-28. That work is programme state around the loop, not a loop feature;
nothing trades off an unpromoted association, and the promotion discipline
above still binds. (Note: `price_pull` was fixed and proven on 2026-12-31;
see Section 3.)

Two worked examples define what "done" looks like:

- **Financial automation.** "Automate a mean-reversion strategy": research
  the approach, gather market data, backtest, train a model, paper-trade,
  measure, iterate — and invest only after human approval, inside position
  limits.
- **ECU reverse-engineering.** Rack, power, meter and cable an ECU; capture
  CAN bus streams and live inputs/outputs with inductive clamps; research
  brick risks from forums; find a tune file and analyse it in a secure
  environment first; build tooling; iterate toward a product. Human approval
  only at dangerous steps (e.g. flashing firmware).

The fleet is the muscle for this loop, not a substitute for it. The loop
works on one node; the fleet (Section 6) now stands at ten online VLAN nodes.

## 2. Verified Shipped State (2027-01-02, at `92ed21fb`)

Major changes landed on `main` since the `2026-11-30` refresh (`01aa651` -> `92ed21fb`):

- **God-file modularization (`T-001`, `T-003`, `T-004`, `T-005`):**
  `freetalon/api.py` (`64e67b9`), `freetalon/orchestrator/judging/` (`daf32bd`),
  `freetalon/orchestrator/looping/` (`90cc349`, PR #25), and
  `freetalon/orchestrator/planning/` (`e44f6b1`, PR #27) all landed on `main`
  behind backwards-compatibility shims.
- **Serving-pool, screening, fleet-gate, operator-CLI & vertical landings (Batches 1R–8 & 10 ASK-4 fast-path landings through `92ed21fb`):**
  - `freetalon/orchestrator/capability_metrics.py` (`ad447d1`, PR #28) for
    *unplanned interventions per 100 project-hours*.
  - Runnable completion gates in `scripts/survival_proof_gate.py`,
    `scripts/clean_install_gate.py`, and `freetalon/recovery/` (`794b814`,
    `d38f96c`, PRs #29 & #31).
  - `PoolRpcWatchdog` RPC leg health & slot-wedge detector (`502716d`, PR #30)
    and OpenAI-compatible SSE streaming transport eliminating 900s non-streaming
    pool timeouts (`980f18a`, PR #36).
  - Fleet-gate draining-node exclusion & unclaimed-shard reroute (`1129f8c`,
    PR #32), confirmation-lane thermal guard (`freetalon/screening/lane_thermal_guard.py`,
    `bdc5cf4`, PR #33), train-clone/sequencer/batch launch guards
    (`freetalon/screening/launch_guards.py`, `565a61b`, PR #34) + teardown-aware
    `>=120s` Ollama residency reset guard (`b589c58c`, PR #87), advisory CI
    `cancel-in-progress` concurrency (`7e9a7c3`, PR #35) + 8-way sharded CI
    (`scripts/run_ci_test_shard.py`, PR #70) + per-test `os.environ`/`os.getcwd()`/
    `sys.path`/`sys.modules` shard leak isolation (`0650bd76`, PR #89), bounded
    fan verify/apply timeouts (PRs #69, #74) wired into `scripts/screening_thermal.sh`
    (`498f736e`, PR #88), NVML & unknown-temp cooldown guards (PR #55), shared
    train launcher + static driver linter (PR #56), driver child-reaping guards
    (PR #57), thermal derate ratchet visibility (PR #78), gate disk-headroom
    preflight (`scripts/gate_disk_headroom.py`, PR #73), test-suite cost auditor
    (`scripts/audit_test_suite_cost.py`, `docs/test-suite-cost-audit.md`, PR #71),
    scope-aware fast-path classifier (`scripts/fast_path_classifier.py`, PR #84),
    unified `freetalon ops` CLI (`freetalon/fleet/ops_cli.py`, 21 domains landed
    on `main`), deterministic cliff-edge classifier (PR #52), ops-watch cron
    freshness (PR #53), fleet pairing-name <-> machine-id identity table (PR #58),
    `test_chirp_observability` UDP bind race fix (`03b37359`, PR #90), and
    suite-harness-error unverified verdict handling (`2091df09`).

- **Default served model (`bms2-s22`):** Adopted on 2026-12-16 as the default
  model across the product, screening harness (`fcf3909`), and content
  generator (`4b6eb9b`). `qwen3.8:27b` remains documented and supported as an
  explicit incumbent/control alternate.
- **Verdict layer & `QUEUE W` / `W4` (`32f3b9b`, `c9ae8b7`, `aa0de59`..`a0cbfef`):**
  - Deterministic evidence decides outcomes: `FAIL` / `PARTIAL` require
    deterministic failed-clause evidence; process endings (escalation, stall,
    blocked, auxiliary timeout) cap at `INCONCLUSIVE`, which is its own
    terminal `PlanStatus` and never stamped `FAILED`.
  - `QUEUE W` (`W1`–`W4`) wired the verdict seam into `LoopRunner._finish_run`,
    added a shared run-wide replan cap across branches (`f8cf446`), scoped
    blocked closures to actually blocked branches (`ea001cc`), pinned clause
    denominators to the named package (`d1f0495`), added scoped verification
    fallback for timed-out clauses (`0d8e540`), grounded replan steering with
    accumulated writes and runnable test modules (`W3-S1`..`W3-S5`), and
    extended the verdict seam to process-terminal `PARTIAL` (`W4` Slices A–B,
    `3e71f3e`, `5fb3dd2`, `a0cbfef`).
- **Planner hardening & localized recovery (`e23e417`..`9a695ba`):**
  - Earlier flag-gated hardening remains in place (anchor-grounding retry,
    chunked plan emission, repair/fill stagnation fingerprinting; critic
    measurement remains default OFF).
  - Localized recovery (`FREETALON_LOCALIZED_RECOVERY_ENABLED`, default OFF,
    flag-off byte-identical) adds locked validated prefixes, minimal delta
    application, sequential single-constraint repair, pass-2 delta completion,
    command-repair salvage with tree grounding, run-scoped recovery ledgers,
    and replay-first trace harness v1 (`8d1baa7`).
  - Re-plan brief payloads are strictly bounded (`120f414`, `2db3fe8`),
    landed-clause facts carry forward across verify-only and non-redeclaring
    versions (`904ab7f`, `8065096`), and unittest module arguments are
    grounded against the worktree with deterministic completion and monotone
    freeze (`9a695ba`).
- **Tool-loop harness (`QUEUE S`, additive — `fd1c8ea`..`8584425`, `e0eca17`):**
  - Additive `ToolLoopRunner` with six fixed tools, pre-send token budgeter,
    deterministic compaction, machinery-executed contract probes, refusal and
    breaker mechanics, and OpenAI-compatible transport (`e0eca17`) for the
    serving-pool profile. Plan-first path remains intact.
- **Fleet jobs, scheduling & pool proxy (`QUEUE V` Slices A–E — `15eac54`..`9493b04`, `802ba6e`):**
  - Slice A: telemetry + census capacity contract, quantized resource
    vocabulary + `/offers`, pinned runner admission arithmetic (observer-clock
    drain wait, package-sensor thermal ceiling), pool addressing + spill,
    claim leases and fencing.
  - Slice B: active sweeper failover/reroute, node-down declarations, shed
    verb + spare-yield reroute, whole-node drain + force-reroute.
  - Slice C: shared `placement_score`, server-steered pool routing, queueing +
    refusal semantics, dynamic concurrency budget derating.
  - Slice E: authenticated pool proxy contract (`E1`), node-runnable
    tool-loop exam payload (`E2`, `scripts/fleet_exam_toolloop.py`),
    cooperative groups + fan-in verdict (`E3`), pool-paced timeout +
    concurrency profile (`E4`), and `E5` slice 1 scorer `INCONCLUSIVE`
    labelling (`802ba6e`).
- **Fleet console, peer gossip & CHIRP (`QUEUE T` + CHIRP Slices 1–4 + SUPERSEDE):**
  - Signed peer gossip (`a002579`), derived fleet field view v2/v3
    (`281972d`, `47662e6`, `90b7b34`), and CHIRP v2 codec, sender sampler,
    pure listener derivations, console emitter/listener wiring, and field-view
    re-feed (`d5a1b26`..`0fcbf42`, console `3.29`).
- **Root channel (Slices 0–4) & Checkout-sync (`b9095c6`..`f57ec54`, `8d2a7d1`):**
  - Signed `kind=node-admin` bundles with publisher-mirrored validation,
    closed op vocabulary, reverse compensation on rollback (`2561046`),
    strict `pool-rpc` system-unit template validation (`53cd600`),
    `capture-framebuffer` op (`49fc663`, console `3.32` — hash-verified live
    capture from `freetalon-9c00` on 2026-12-30), and NTP render +
    provisioning assets born current (`3c005f2`, `f57ec54`).
  - Checkout-sync S1 (`8d2a7d1`): signed git-bundle node checkout sync.
- **Install pathway front door (`9349def`, `c7bc08e`, `de86be2`):**
  - `install.sh`, `install.ps1`, `freetalon/installpath/` (QR bootstrap
    tokens, encoder, LAN module server), and dashboard QR card.
- **Test suite gate (verified 2026-12-30 on `a0cbfef` and continuously through Batch 8 `92ed21fb`):**
  - 10-shard fleet gate & sharded clean-room gate pass at every batch train tip
    (4,424+ tests, `0` failures, `0` errors; up from `2,222` tests at `01aa651`).

## 3. Completion Criteria & What Is NOT Yet Proven (Reconciled 2027-01-02 at `92ed21fb`)

FreeTalon is a heavily tested engineering system, **not** yet a finished
autonomous product. Code landed and unit-tested is strictly distinguished from
live end-to-end proof:

1. **Headline completion criterion — UNMET:** No tenant runs unattended
   without operator/agent babysitting (Stewbert).
2. **Capability metric — LANDED IN CODE (`ad447d1`); LIVE DATA OPEN:**
   *Unplanned interventions per 100 project-hours* is instrumented in
   `freetalon/orchestrator/capability_metrics.py` (PR #28); live multi-day
   tenant baseline data points remain open.
3. **E5 live proof — CODE BLOCKERS LANDED (`502716d`, `980f18a`); LIVE RE-PROOF OPEN:**
   Scorer honesty (`802ba6e`), `PoolRpcWatchdog` (`502716d`, PR #30), and
   OpenAI-compatible SSE streaming transport (`980f18a`, PR #36) are landed on
   `main`; live E5 re-proof execution remains open pending the GPU lane.
4. **W4 Slice C & W5 acceptance — W4 CLOSED; TASK B VALIDATION IN FLIGHT:**
   W4 Task B `n=12` at `a0cbfef` closed `12/12` COMPLETED (`17/17` every run).
   W5 verifier-invalid fix (`362d702`), `317-A` (`556f8a3`), and run-326
   suite-harness-error fix (`2091df09`) are landed on `main`; Task B validation
   at `bd3876cc` is in flight (`4` clean + `1` genuine `FAILED` of `12` as of
   2027-01-02 02:52 PT).
5. **Survival proofs & Clean-install gate — LANDED IN CODE (`794b814`, `d38f96c`); LIVE RUNS OPEN:**
   Runnable gates exist in `scripts/survival_proof_gate.py`,
   `scripts/clean_install_gate.py`, and `freetalon/recovery/` (PRs #29, #31,
   unit-tested); live fleet fault-injection and fresh-host docs-alone run
   records remain open.
6. **CHIRP peer observability — LANDED IN CODE (`d458bbd`); DEPLOY OPEN:**
   Read-only local socket, `--chirp-peers` CLI, and gossip counters landed on
   `main` (`d458bbd`); node bundle deploy remains open.
7. **Finance assessment leg — FIXED + PROVEN (2026-12-31):** `price_pull` was
   fixed with per-symbol isolation and tagged Yahoo fallback (`1,224` rows /
   `24` symbols through `2026-12-30`, tests `77/77`).
8. **`inertiald.com` intent return path — RECOVERED; CRON FRESHNESS LANDED IN CODE (`fcbbcf45`):**
   `dashboard_intent_poller` recovered (heartbeat state file + flock fix;
   round-trip intents proven both directions); cron-freshness watcher landed
   in code via Batch 4 (PR #53, `fcbbcf45`), live cron deploy remains open.
9. **Cliff-edge & connector policy — CLASSIFIER LANDED IN CODE (`2a953242`); PAT ASK CLOSED (2027-01-01):**
   Deterministic cliff-edge classifier landed in Batch 3 (PR #52, `2a953242`).
   Pat resolved Ask `#2` on 2027-01-01 keeping blanket GitHub access for
   `ghmcp` (no fine-grained PAT swap or bind tightening owed).

## 4. The Loop — Phases and Current State

| Phase | What it means | State at `92ed21fb` |
|---|---|---|
| Intake | Turn a request into a validated `TaskIntent`, with budgets, risk limits and forbidden actions captured as constraints | Works: validated `TaskIntent`; budgets, risk limits and forbidden actions captured as constraints |
| Plan | Produce a DAG with acceptance criteria per node | Works: DAG with per-node acceptance criteria, contract pinning, unittest grounding, monotone freeze, bounded re-plan briefs; chunked emission & localized recovery available behind flags (default OFF) |
| Execute | Run nodes through the tool registry (or additive `ToolLoopRunner`) | Works: exit codes and criteria measured off-loop; additive `ToolLoopRunner` (`QUEUE S`) available alongside plan-first loop |
| Measure | Record what actually happened (exit codes, outputs, metrics) | Works: `measure.py` evaluates criteria deterministically; verdicts `PASS`/`FAIL`/`UNMEASURABLE`, structured `timed_out`; `measurements.jsonl` per run |
| Judge | Decide pass/fail against acceptance criteria | Works: `judge.py` (`CONTINUE`/`RETRY`/`REPLAN`/`ESCALATE`), run-wide replan cap, scoped blocked closure, deterministic verdict seam (`INCONCLUSIVE` terminal `PlanStatus` for process endings) |
| Re-plan | On failure, plan again from the measurements | Works: bounded structured re-plan briefs, delta validation, landed-clause carry-forward, stagnation fingerprinting & localized recovery behind flags |
| Remember | Keep hypothesis, measurement, next try across runs | Works: `ExperimentStore` (SQLite); deterministic lessons written at judge time; repeated failed approaches refused before running |
| Research | Gather data, research risks, fetch files — with provenance | Works: research claw (DuckDuckGo best-effort + Stack Exchange + Wikipedia), dataset provenance sidecars, read-only sandbox |
| Gate | Pause for human approval before irreversible actions (invest, flash) | Works: hash-bound expiring `GatePacket`s (deny on timeout), denial never re-asked; dashboard + API approve/deny |

The full loop design lives in "FreeTalon Autonomous Loop Design" (home-lab
goal docs, 2026-11-14). This plan is the execution schedule for it.

## 5. Milestones

### M0–M5 — Single-Node Loop & Verticals (DONE 2026-11-14)

- **M0 — Run and measure (DONE 2026-11-14):** Deterministic measurement
  (`orchestrator/measure.py`), run directories (`run_store.py`), `LoopRunner`
  (`loop.py`), conservative `RunBudget` defaults, vLLM deferred in favor of
  Ollama.
- **M1 — Re-plan from measurements (DONE 2026-11-14):** `judge.py` four-way
  decisions, budget accounting, duplicate-approach rejection, LLM
  `replan_from_brief`.
- **M2 — Experiment memory (DONE 2026-11-14):** `ExperimentStore` in SQLite,
  deterministic factual lessons, pre-run refusal of repeated failed
  approaches without `differs_by`.
- **M3 — Research and data tools (DONE 2026-11-14):** `research.py` and
  read-only `sandbox.py` with source/hash provenance.
- **M4 — Approval gates (DONE 2026-11-14):** `gates.py`, `AWAITING_APPROVAL`
  plan state, hash-bound expiring approvals, `/gates` API + dashboard UI.
- **M5 — Verticals (finance + ECU) (DONE 2026-11-14):** `finance.py` (paper
  mode only, position caps, kill switch, refusing invest stub) and `ecu.py`
  (simulated CAN capture, verified backup, tune surface, refusing flash stub).

### M6 — Fleet (10 nodes online; cluster control & observability open)

- **Verified fleet state (2026-12-30):** Ten Intel NUC nodes are imaged and
  online on the fleet VLAN 50 segment, all reachable by machine-id with
  `freetalon-node-console.service` active (`10/10`), idle temperatures
  `31–56 °C`, and disk usage `1–8%`.
- **Shipped fleet machinery:** Provisioning tree (`freetalon/provisioning`),
  EdgeSwitch drivers (`freetalon/fleet/switch_driver.py`), pairing store +
  server (`freetalon/pairing`), Node Console (`3.32`), peer gossip + CHIRP v2,
  derived field view v3, signed update & root-channel `node-admin` bundles
  (Slices 0–4, including hash-verified `capture-framebuffer`), signed
  git-bundle checkout sync (`S1`), unified `freetalon ops` CLI (`21` domains),
  and `QUEUE V` fleet-jobs scheduling / failover / pool proxy.
- **Still open under M6:**
  - Cluster control build-out (decided 2026-11-24: Proxmox-style stock Ubuntu
    quorum + replicated config, no single-master control plane) remains open
    for live multi-node deployment (in-repo modules landed).
  - Programmatic CHIRP peer-table observability (`d458bbd`) and fleet
    pairing-name <-> machine-id identity table (PR #58, `2b85f5bf`) are
    landed in code on `main`; node bundle deploy remains open.
  - Hardware follow-ups: node `792b` load-thermal cooling check; `seeker7`
    `CPU 2 Bank 5` MCE recurrence and disk pressure (90% full).
  - Imaging still begins with an interactive offline wipe (ShredOS).

Fleet hardware: Intel NUC Extreme nodes (CPU-only, subset carrying dual-port
100G QSFP NICs linked via 1m DAC in a ring; EdgeSwitch 48 Lite handles 1G
provisioning/management only). Provisioning uses isolated unrouted VLAN 40
(`10.40.0.0/24`) with no secrets in the boot chain.

## 6. Version Control, Verification & Co-Ownership Rules

- **Branches & PRs:** Feature and ledger work happens on `dev/*` branches
  (including `dev/ledger-<task-id>` for two-agent ledger tasks). Code changes
  target `main` via Pull Requests or verified fast-forward merges; Stewbert
  acts as single-writer merger to `main` for concurrency hygiene. Never push
  unverified work directly to `main`.
- **Two-agent work ledger (`agent-ledger` branch):** Task briefs
  (`ledger/tasks/`) and completion/coordination records (`ledger/responses/`)
  live exclusively on the `agent-ledger` branch — not on `main`.
- **Verification house rule:**
  - The **local standing bar** (fast scoped checks for isolated/additive PRs
    under ASK-4 fast-path via `scripts/fast_path_classifier.py`, batched fleet
    + clean-room gate for coupled/shared machinery, secrets scan, and nightly
    full gate backstop) is authoritative.
  - **Hosted GitHub Actions `Tests` CI is advisory only** — it is inspected
    for genuine defects, but if hosted CI and the local bar disagree, the
    local bar wins and the discrepancy is filed rather than obeyed.
  - `secrets-scan.yml` (gitleaks) runs on push and PR;
    `trusted-dependency-policy.yml` runs on `main` pushes and PRs.
- **Commit hygiene:** Logical chunks, subject `<= 72` chars, detail in body.
  Never commit local-only artefacts (`*.bak`, `*.db`, `.env`, `Modelfile`,
  `models/`, `generated/`, `.venv`, logs). `requirements.txt` is
  `pip-compile`-generated with SHA-256 hashes; never hand-edit it.
- **Architecture / modularization wall:**
  - **Landed (`T-001`, `64e67b9`, 2026-12-31):** `freetalon/api.py`'s 12-def
    pin was lifted per Pat's 2026-12-29 option (b) decision; `do_GET`/`do_POST`
    are decomposed into named route handlers backed by `API_ROUTES`, and
    guardrail tests use dynamic counts. The exam harness's separate no-touch
    rule on `api.py` during exam runs stays intact.
  - **Modularization sequence progress (ALL 4 LANDED):** `api.py` (`T-001`,
    landed `64e67b9`) -> `judge.py` (`T-003`, landed `daf32bd` via `judging/`
    + shim) -> `loop.py` (`T-004`, landed `90cc349` via `looping/` + shim) ->
    `planner.py` (`T-005`, landed `e44f6b1` via 12-module `planning/` +
    `_PlannerShimModule`).

## 7. Hardware & Infrastructure Track

- **Switch:** Ubiquiti EdgeSwitch 48 Lite (`ES-48-LITE`, managed L2/L3,
  48x 1G + 2x SFP + 2x SFP+).
- **`seeker7` (primary compute node):** ASUS TUF GAMING X570-PLUS (WI-FI),
  Ryzen 9 5900X, 64 GB RAM, EVGA RTX 3090 24 GB (persistent 300 W power limit
  via systemd, 100% fan + bounded fan helpers wired into
  `scripts/screening_thermal.sh` + 85 °C / 90 °C screening thermal guards in
  code), Ubuntu Budgie 24.04, BIOS 5021, legacy/CSM boot (UEFI conversion
  deferred). Open risks: `CPU 2 Bank 5` MCE recurrence (`2026-12-29`), disk at
  90%, resident serving pool not yet wrapped by thermal watchdog.
- **`seeker88` (auxiliary node):** Ryzen 5 2600, 32 GB RAM, RTX 3060 Ti
  8 GB, Ubuntu 24.04. Hosts `inertiald.com` and the `ghmcp` repo bridge
  (disk reclaimed to 13% on 2026-12-30).
- **Fleet nodes:** Ten joined Intel NUC nodes on VLAN 50; RAM/SSD inventoried
  at first boot.
- **Provisioning:** Ubuntu Server 24.04.5 is today's OS pin (swappable
  parameter, not an architectural lock). Netboot-installed (iPXE +
  autoinstall + cloud-init) on isolated VLAN 40 with `boot=casper` on every
  production `boot.ipxe` and GRUB kernel line. Provisioning assets are now
  born current (`f57ec54`).
- **Persistence boundary:** Persistence, backup, and quorum are bolt-on,
  user-configured product features — never infrastructure supplied by an
  operator's own machines or accounts.

## 8. Standup & Status Record

`STATUS.md` is the concise current-state snapshot (verified assets, unproven
product gaps, shipped milestones, active work, blockers, and next steps),
updated when verified state changes. Operational day-by-day queue tracking
lives outside the repo (`TRACKER.md`); `STATUS.md` stays honest, concise, and
safe for a cold reader.

## 9. Design Document Alignment (2026-11-14)

Alignment with "FreeTalon Autonomous Loop Design" (12-page PDF, home-lab goal
docs, 2026-11-14):

- Milestones M0–M4 map to the design's five phases (Run & measure, Judge &
  re-plan, Experiment memory, Research tools, Approval gates); M5 (verticals)
  and M6 (fleet) sit on top.
- Measurement contract: deterministic evaluators (`exit_code`, `file_exists`,
  `file_matches`, `metric`, `tests_pass`, `custom_check`) emitting
  `PASS` / `FAIL` / `UNMEASURABLE`. A node succeeds only when execution
  completed AND measurement passed; the judge never lowers thresholds.
- Runs live under `freetalon-workspace/runs/<run-id>/` with `contract.json`,
  numbered `plan.json` versions, per-node outputs/artifacts,
  `measurements.jsonl`, `memory.jsonl`, `gates/`, and `summary.md`.
- Gate packets carry action, evidence, risks, and reversibility; approvals
  are hash-bound (excluding growing evidence), expiring, and never re-asked
  after denial.
- Default budgets (`RunBudget`): 3600s wall clock, 3 attempts per hypothesis,
  3 re-plans (now bounded run-wide across branches), 50 nodes, `$0` real
  money (paper/dry-run default).