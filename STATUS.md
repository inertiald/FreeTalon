# FreeTalon — Status

**As of:** 2027-01-01  
**Mainline (`origin/main`):** `2091df0987fe533a5f885a51a1551421279a8b01`  
**Plan:** `PLAN.md`  
**Historical archive:** The 2026-11-14 through 2026-11-20 day-by-day standup log (5,770 lines) is preserved in git history at commit `f752def` (`git show f752def:STATUS.md`).

> **Honesty standard:** This file separates **verified** state (confirmed by live observation or test execution) from **unproven** claims and broken legs. Code landed and unit-tested is marked **LANDED IN CODE** rather than **LIVE-PROVEN** until an end-to-end live run record exists. When in doubt, an item is marked unproven.

---

## Verified Health & Working Surfaces (2027-01-01)

- **Core test suite (`VERIFIED` through `2091df09`):**
  - Batched merge trains **1R** (`1fa4ad2`), **2R** (`5828b989`), **3** (`2a953242`), and **4** (`2091df09`) all passed the full fleet gate, sharded clean-room gate, and local gitleaks secrets scan (`0` failures, `0` errors, secrets clean).
  - Verification rule: the local standing bar is authoritative, with **ASK-4 fast-path** now in force (isolated/additive PRs land on fast scoped checks, coupled/shared-machinery work rides the batch gate, nightly full gate backstops); hosted GitHub Actions `Tests` CI is advisory only (8-way sharded via PR #70 with `cancel-in-progress` concurrency on `7e9a7c3`).
- **Modularized orchestrator & API (`VERIFIED` on `main`):**
  - All four god-file decompositions (`T-001` `api.py` `64e67b9`, `T-003` `judge.py` -> `judging/` `daf32bd`, `T-004` `loop.py` -> `looping/` `90cc349`, `T-005` `planner.py` -> `planning/` `e44f6b1`) are landed on `main` with backwards-compatibility shims and zero test regressions.
- **Fleet & root channel (`VERIFIED`):**
  - `10/10` VLAN 50 NUC nodes online, NTP-synced (`10/10`), and reachable by machine-id.
  - `freetalon-node-console.service` active on `10/10` nodes; idle temps `31–56 °C`; disks `1–8%`.
  - Root-channel `capture-framebuffer` op verified live on `freetalon-9c00` (exact SHA-256 match); stale `capture_detail` carryover defect fixed (`eaccdc5`).
- **Compute & web infrastructure (`VERIFIED`):**
  - `seeker7` (RTX 3090, 24 GB): persistent 300 W power limit via systemd, 100% fan, bounded fan readback/set-path timeout guards (`#69`, `#74`), NVML error-string & unknown-temp cooldown guards (`#55`), and 85 °C / 90 °C screening thermal guards in code.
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
| W4 Slice C & W5 re-measure | **W4 CLOSED; W5 CONFIRMATION IN FLIGHT** | W4 Task B `n=12` at `a0cbfef`: `12/12` COMPLETED, `17/17` every run. W5 verifier-invalid fix (`362d702`), `317-A` (`556f8a3`), and run-326 suite-harness-error fix (`2091df09`) are landed on `main`; confirmation batch at `556f8a3` in flight. |
| Survival proofs | **LANDED IN CODE (`794b814`, `d38f96c`); LIVE RUN OPEN** | Runnable gate scripts (`scripts/survival_proof_gate.py` + `freetalon/recovery/`) landed and unit-tested (PRs #29, #31); live fleet fault-injection run record remains open. |
| Clean-install gate | **LANDED IN CODE (`794b814`, `d38f96c`); LIVE RUN OPEN** | Runnable gate scripts (`scripts/clean_install_gate.py` + `freetalon/recovery/`) landed and unit-tested (PRs #29, #31); live fresh-host docs-alone execution record remains open. |
| CHIRP peer observability | **LANDED IN CODE (`d458bbd`); DEPLOY OPEN** | Read-only local socket + `--chirp-peers` CLI + gossip counters landed on `main` (`d458bbd`); node bundle deploy remains open. |
| Finance assessment leg | **FIXED + PROVEN (2026-12-31)** | `price_pull` fixed (per-symbol isolation + tagged Yahoo fallback; `1,224` rows / `24` symbols through `2026-12-30`, tests `77/77`). |
| `inertiald.com` intent return path | **RECOVERED; CRON FRESHNESS LANDED IN CODE (`fcbbcf45`)** | `dashboard_intent_poller` recovered (heartbeat state file + flock fix; round-trip intents proven both directions); cron-freshness watcher landed in code via Batch 4 (PR #53, `fcbbcf45`), live cron deploy remains open. |
| Cliff-edge & connector hardening | **CLASSIFIER LANDED IN CODE (`2a953242`); PAT MIGRATION OPEN** | Deterministic cliff-edge classifier landed in Batch 3 (PR #52, `2a953242`); `ghmcp` migration from account-wide OAuth token (`0.0.0.0:8790`) to a fine-grained single-repo PAT remains open. |

---

## Done (Major Landings on `main` Since 2026-11-30)

- **God-file modularization (`T-001`, `T-003`, `T-004`, `T-005`):** Decomposed `freetalon/api.py` (`64e67b9`, lifting the 12-def pin), `freetalon/orchestrator/judge.py` -> `judging/` (`daf32bd`), `freetalon/orchestrator/loop.py` -> `looping/` (`90cc349`, PR #25), and `freetalon/orchestrator/planner.py` -> `planning/` 12-module package (`e44f6b1`, PR #27), all behind backwards-compatibility shims.
- **Serving-pool, screening & fleet-gate resilience (PRs #30, #32–#36, Batches 1R–4 through `2091df09`):** `PoolRpcWatchdog` RPC leg health & slot-wedge detector (`502716d`), fleet gate draining-node exclusion & unclaimed-shard reroute (`1129f8c`), confirmation-lane thermal guard & roster pre-check (`bdc5cf4`), train-clone/sequencer/batch launch guards (`565a61b`), advisory CI `cancel-in-progress` concurrency (`7e9a7c3`) + 8-way sharded CI (`#70`), OpenAI-compatible SSE streaming transport (`980f18a`), bounded fan readback/set-path timeout guards (`#69`, `#74`), thermal derate ratchet visibility (`#78`), NVML mismatch & unknown-temp cooldown guards (`#55`), shared `train_launcher_common.sh` + static driver linter (`#56`), driver child-reaping & worktree-orphan guards (`#57`), and suite-harness-error unverified verdict handling (`2091df09`).
- **Product gates, verticals & fleet modules (PRs #28–#29, #31, Batches 1R–4):** Capability-metric tracker (`freetalon/orchestrator/capability_metrics.py`, `ad447d1`), runnable survival-proof & clean-install gates (`scripts/survival_proof_gate.py`, `scripts/clean_install_gate.py`, `freetalon/recovery/`, `794b814` & `d38f96c`), installpath/browser-view/storage/computer-use/cluster-control/finance/OSINT/research modules (`#37`–`#47`), node-admin bundle & pool preflight (`#48`, `#49`), goal-forbidden target validator (`#50`), adaptive CPU thermal envelope (`#51`), deterministic cliff-edge classifier (`#52`), ops-watch cron freshness (`#53`), project runtime (`#54`), and fleet pairing-name <-> machine-id identity table (`#58`).
- **Verdict layer & `QUEUE W` (`W1`–`W5`, through `2091df09`):** Deterministic evidence decides `FAIL`/`PARTIAL`; process endings cap at terminal `INCONCLUSIVE`; run-wide replan cap across branches; scoped blocked closure; package-pinned clause denominator; W3 replan grounding/steering; W4 Slices A–B (`declared-implements` union + verdict seam on process-terminal `PARTIAL`); W5 verifier-invalid mislabel guard (`362d702`), `317-A` (`556f8a3`), and run-326 harness-error unverified guard (`2091df09`).
- **Root channel (Slices 0–4) & Checkout-sync (`S1`):** Signed `kind=node-admin` bundles with publisher-mirrored validation, reverse rollback compensation, strict `pool-rpc` system-unit template, `capture-framebuffer` (console `3.32`) + stale `capture_detail` fix (`eaccdc5`), NTP render + provisioning assets born current, and signed git-bundle node checkout sync.
- **Fleet jobs & pool proxy (`QUEUE V` Slices A–E):** Capacity/telemetry contracts, quantized resource offers, pinned runner admission arithmetic, claim leases/fencing, active sweeper failover/reroute, drain/shed/force-reroute, shared `placement_score` + server-steered routing + dynamic concurrency derating + derate unwind visibility (`#78`), authenticated pool proxy (`E1`), node-runnable tool-loop exam payload (`E2`–`E4`), and `E5` slice 1 scorer `INCONCLUSIVE` labelling.
- **CHIRP & Derived Fleet View (`QUEUE T` + CHIRP Slices 1–4 + `d458bbd`):** Signed peer gossip, derived field view v3 calibrated to live fleet signal, CHIRP v2 codec/sampler/listener/console wiring, and programmatic peer-table socket/CLI (`d458bbd`).
- **Tool-loop harness (`QUEUE S`, additive):** `ToolLoopRunner` with six fixed tools, token budgeter, deterministic compaction, machinery-executed contract probes, refusal/breaker controls, and SSE-streaming OpenAI-compatible pool transport (`980f18a`).
- **Install front door & default model:** `install.sh`, `install.ps1`, `freetalon/installpath/` (QR bootstrap + LAN module server), dashboard QR card, and `bms2-s22` adopted as default model across product, screening, and content.

---

## Doing

- **Fast-path & remaining 15-PR tail drain (`#59`–`#68`, `#71`–`#73`, `#75`–`#76`):** Batches 1R (`1fa4ad2`), 2R (`5828b989`), 3 (`2a953242`), and 4 (`2091df09`) have all landed on `main`. **ASK-4 fast-path** is now in force (PRs `#73`, `#75`, `#76` ACCEPTED for fast-path landing on scoped checks, followed by the remaining 12 additive/isolated PRs `#59`–`#68`, `#71`–`#72`).
- **W5 confirmation batch (`556f8a3`):** Task B `n=12` confirmation batch in flight on `seeker7`.

---

## Blocked / Hardware & Security Open Items

- **Live E5 re-proof (unblocked in code, pending GPU lane):** SSE streaming (`980f18a`) and `PoolRpcWatchdog` (`502716d`) are landed; live E5 re-proof waits for the GPU lane after the W5 confirmation batch completes.
- **`seeker7` hardware & disk:** Recurred `CPU 2 Bank 5` MCE on `2026-12-29` sync-flood reboot; disk at `90%`; resident serving pool thermal watchdog deployment pending (gate disk-headroom preflight & pruner queued in fast-path PR #73).
- **Fleet node `792b`:** Load-thermal cooling path check and dead RTC battery open.
- **Bridge & credential hardening:** `ghmcp` currently runs on an account-wide OAuth token and binds `0.0.0.0:8790` (fine-grained single-repo PAT migration open); deterministic cliff-edge classifier is landed in code (`2a953242`, PR #52).

---

## Next

1. Fast-path land accepted isolated/additive PRs (`#73`, `#75`, `#76`) and drain the remaining 12-PR tail (`#59`–`#68`, `#71`–`#72`) under ASK-4 fast-path rules.
2. Run the live `E5` re-proof against `main` (SSE streaming + `PoolRpcWatchdog`) and record live baseline runs for `scripts/survival_proof_gate.py`, `scripts/clean_install_gate.py`, and `capability_metrics.py`.
3. Close remaining live ops deploys: `ops_watch` cron-freshness deployment (`fcbbcf45`), CHIRP (`d458bbd`) node bundle deploy, and `seeker7` disk cleanup.
4. Profile and cut redundant test-suite wall time using the queued test-suite cost auditor (PR #71) and decoupling work under ASK-4.