# FreeTalon — Status

**As of:** 2027-01-01  
**Mainline (`origin/main`):** `980f18a7dae80348b1a5622d9b9307cb33124187`  
**Plan:** `PLAN.md`  
**Historical archive:** The 2026-11-14 through 2026-11-20 day-by-day standup log (5,770 lines) is preserved in git history at commit `f752def` (`git show f752def:STATUS.md`).

> **Honesty standard:** This file separates **verified** state (confirmed by live observation or test execution) from **unproven** claims and broken legs. Code landed and unit-tested is marked **LANDED IN CODE** rather than **LIVE-PROVEN** until an end-to-end live run record exists. When in doubt, an item is marked unproven.

---

## Verified Health & Working Surfaces (2027-01-01)

- **Core test suite (`VERIFIED` on `980f18a`):**
  - Solo fleet + clean-room gate at `980f18a`: `4,598` ran, `0` failures, `0` errors, local secrets scan clean.
  - Verification rule: the local standing bar (scoped tests per change, secrets scan, full fleet/clean-room gate) is authoritative; hosted GitHub Actions `Tests` CI is advisory only (now serialized with `cancel-in-progress` concurrency on `7e9a7c3`).
- **Modularized orchestrator & API (`VERIFIED` on `main`):**
  - All four god-file decompositions (`T-001` `api.py` `64e67b9`, `T-003` `judge.py` -> `judging/` `daf32bd`, `T-004` `loop.py` -> `looping/` `90cc349`, `T-005` `planner.py` -> `planning/` `e44f6b1`) are landed on `main` with backwards-compatibility shims and zero test regressions.
- **Fleet & root channel (`VERIFIED`):**
  - `10/10` VLAN 50 NUC nodes online, NTP-synced (`10/10`), and reachable by machine-id.
  - `freetalon-node-console.service` active on `10/10` nodes; idle temps `31–56 °C`; disks `1–8%`.
  - Root-channel `capture-framebuffer` op verified live on `freetalon-9c00` (exact SHA-256 match); stale `capture_detail` carryover defect fixed (`eaccdc5`).
- **Compute & web infrastructure (`VERIFIED`):**
  - `seeker7` (RTX 3090, 24 GB): persistent 300 W power limit via systemd, 100% fan, and 85 °C / 90 °C screening thermal guards in code.
  - `seeker88` (RTX 3060 Ti, 8 GB): disk at `13%` (685.3 GB Docker build cache reclaimed 2026-12-30); `inertiald.com` and `/ghmcp/health` returning HTTP `200`.
- **Two-agent repo bridge (`VERIFIED END-TO-END`):**
  - `ghmcp` bridge verified live on read (`200`), write (`201`), `get_file` >1 MB slicing, and `content_b64`; work ledger aligned exclusively on branch `agent-ledger` (`ledger/tasks/`, `ledger/responses/`, `ledger/BOARD.md`, `ledger/context/`).

---

## Unproven Product Criteria, Open Gaps & Broken Legs

| Area | Status | Verified Reality (2027-01-01) |
|---|---|---|
| Headline tenant criterion | **UNMET** | No tenant runs unattended without operator/agent babysitting. |
| Capability metric | **LANDED IN CODE (`ad447d1`); LIVE DATA OPEN** | *Unplanned interventions per 100 project-hours* instrument landed in `freetalon/orchestrator/capability_metrics.py` (PR #28); live multi-day tenant baseline data points remain open. |
| E5 live proof | **CODE BLOCKERS LANDED (`502716d`, `980f18a`); LIVE RE-PROOF OPEN** | Scorer `INCONCLUSIVE` labelling (`802ba6e`), serving-pool RPC leg watchdog (`502716d`, PR #30), and OpenAI SSE streaming transport (`980f18a`, PR #36) are landed on `main`; live E5 re-proof run remains open. |
| W4 Slice C & W5 re-measure | **W4 CLOSED; W5 CONFIRMATION IN FLIGHT** | W4 Task B `n=12` at `a0cbfef`: `12/12` COMPLETED, `17/17` every run. W5 verifier-invalid fix landed (`362d702`); confirmation batch at `794b814` in flight. |
| Survival proofs | **LANDED IN CODE (`794b814`, `d38f96c`); LIVE RUN OPEN** | Runnable gate scripts (`scripts/survival_proof_gate.py` + `freetalon/recovery/`) landed and unit-tested (PRs #29, #31); live fleet fault-injection run record remains open. |
| Clean-install gate | **LANDED IN CODE (`794b814`, `d38f96c`); LIVE RUN OPEN** | Runnable gate scripts (`scripts/clean_install_gate.py` + `freetalon/recovery/`) landed and unit-tested (PRs #29, #31); live fresh-host docs-alone execution record remains open. |
| CHIRP peer observability | **LANDED IN CODE (`d458bbd`); DEPLOY OPEN** | Read-only local socket + `--chirp-peers` CLI + gossip counters landed on `main` (`d458bbd`); node bundle deploy remains open. |
| Finance assessment leg | **FIXED + PROVEN (2026-12-31)** | `price_pull` fixed (per-symbol isolation + tagged Yahoo fallback; `1,224` rows / `24` symbols through `2026-12-30`, tests `77/77`). |
| `inertiald.com` intent return path | **RECOVERED; CRON FRESHNESS OPEN** | `dashboard_intent_poller` recovered (heartbeat state file + flock fix; round-trip intents proven both directions); cron-freshness wiring remains open (PR #53 queued). |

---

## Done (Major Landings on `main` Since 2026-11-30)

- **God-file modularization (`T-001`, `T-003`, `T-004`, `T-005`):** Decomposed `freetalon/api.py` (`64e67b9`, lifting the 12-def pin), `freetalon/orchestrator/judge.py` -> `judging/` (`daf32bd`), `freetalon/orchestrator/loop.py` -> `looping/` (`90cc349`, PR #25), and `freetalon/orchestrator/planner.py` -> `planning/` 12-module package (`e44f6b1`, PR #27), all behind backwards-compatibility shims.
- **Serving-pool & fleet-gate resilience (PRs #30, #32–#36):** `PoolRpcWatchdog` RPC leg health & slot-wedge detector (`502716d`), fleet gate draining-node exclusion & unclaimed-shard reroute (`1129f8c`), confirmation-lane thermal guard & roster pre-check (`bdc5cf4`), train-clone/sequencer/batch launch guards (`565a61b`), advisory CI `cancel-in-progress` concurrency (`7e9a7c3`), and OpenAI-compatible SSE streaming transport eliminating 900s non-streaming pool timeouts (`980f18a`).
- **Product gates & capability instrumentation (PRs #28, #29, #31):** Capability-metric tracker (`freetalon/orchestrator/capability_metrics.py`, `ad447d1`), runnable survival-proof & clean-install gates (`scripts/survival_proof_gate.py`, `scripts/clean_install_gate.py`, `freetalon/recovery/`, `794b814` & `d38f96c`).
- **Verdict layer & `QUEUE W` (`W1`–`W5`, through `362d702`):** Deterministic evidence decides `FAIL`/`PARTIAL`; process endings cap at terminal `INCONCLUSIVE`; run-wide replan cap across branches; scoped blocked closure; package-pinned clause denominator; W3 replan grounding/steering; W4 Slices A–B (`declared-implements` union + verdict seam on process-terminal `PARTIAL`); W5 verifier-invalid mislabel guard (`362d702`).
- **Root channel (Slices 0–4) & Checkout-sync (`S1`):** Signed `kind=node-admin` bundles with publisher-mirrored validation, reverse rollback compensation, strict `pool-rpc` system-unit template, `capture-framebuffer` (console `3.32`) + stale `capture_detail` fix (`eaccdc5`), NTP render + provisioning assets born current, and signed git-bundle node checkout sync.
- **Fleet jobs & pool proxy (`QUEUE V` Slices A–E):** Capacity/telemetry contracts, quantized resource offers, pinned runner admission arithmetic, claim leases/fencing, active sweeper failover/reroute, drain/shed/force-reroute, shared `placement_score` + server-steered routing + dynamic concurrency derating, authenticated pool proxy (`E1`), node-runnable tool-loop exam payload (`E2`–`E4`), and `E5` slice 1 scorer `INCONCLUSIVE` labelling.
- **CHIRP & Derived Fleet View (`QUEUE T` + CHIRP Slices 1–4 + `d458bbd`):** Signed peer gossip, derived field view v3 calibrated to live fleet signal, CHIRP v2 codec/sampler/listener/console wiring, and programmatic peer-table socket/CLI (`d458bbd`).
- **Tool-loop harness (`QUEUE S`, additive):** `ToolLoopRunner` with six fixed tools, token budgeter, deterministic compaction, machinery-executed contract probes, refusal/breaker controls, and SSE-streaming OpenAI-compatible pool transport (`980f18a`).
- **Install front door & default model:** `install.sh`, `install.ps1`, `freetalon/installpath/` (QR bootstrap + LAN module server), dashboard QR card, and `bms2-s22` adopted as default model across product, screening, and content.

---

## Doing

- **Batch merge-train drain (PRs `#37`–`#75`):** 39 disjoint parallel `dev/ledger-*` PRs open on `inertiald/FreeTalon`, transitioning from solo trains to batched merge trains (Batch 1: PR `#70` 8-way sharded hosted CI + PRs `#37`–`#41` currently bisecting 31 `test_orchestrator_llm.py` planner-retry failures).
- **W5 confirmation batch (`794b814`):** Task B `n=12` confirmation batch in flight on `seeker7`.

---

## Blocked / Hardware & Security Open Items

- **Live E5 re-proof (unblocked in code, pending GPU lane):** SSE streaming (`980f18a`) and `PoolRpcWatchdog` (`502716d`) are landed; live E5 re-proof waits for the GPU lane after the W5 confirmation batch completes.
- **`seeker7` hardware & disk:** Recurred `CPU 2 Bank 5` MCE on `2026-12-29` sync-flood reboot; disk at `86%` (`742G/916G`); resident serving pool thermal watchdog deployment pending.
- **Fleet node `792b`:** Load-thermal cooling path check and dead RTC battery open.
- **Bridge & credential hardening:** `ghmcp` currently runs on an account-wide OAuth token and binds `0.0.0.0:8790` (fine-grained single-repo PAT migration open); cliff-edge classifier hardened in PR #52 (queued for merge train).

---

## Next

1. Complete Batch 1 bisect (`#70`, `#37`–`#41`) and drain the accepted disjoint PR queue (`#42`–`#75`) via batched merge trains.
2. Run the live `E5` re-proof against `980f18a` (SSE streaming + `PoolRpcWatchdog`) and record live baseline runs for `scripts/survival_proof_gate.py`, `scripts/clean_install_gate.py`, and `capability_metrics.py`.
3. Close remaining ops wiring: `dashboard_intent_poller` cron-freshness check and CHIRP (`d458bbd`) node bundle deploy.
4. Profile and cut redundant test-suite wall time using the queued test-suite cost auditor (PR #71) and 8-way sharded CI runner (PR #70).
