# FreeTalon — Status

**As of:** 2027-01-01  
**Mainline (`origin/main`):** `a0cbfef5a63eb6d68be1c510310f353d773313f7`  
**Plan:** `PLAN.md`  
**Historical archive:** The 2026-11-14 through 2026-11-20 day-by-day standup log (5,770 lines) is preserved in git history at commit `f752def` (`git show f752def:STATUS.md`).

> **Honesty standard:** This file separates **verified** state (confirmed by live observation or test execution) from **unproven** claims and broken legs. When in doubt, an item is marked unproven.

---

## Verified Health & Working Surfaces (2026-12-30)

- **Core test suite (`VERIFIED` on `a0cbfef`):**
  - 10-shard fleet gate: `4,424` ran, `13` skipped, `reconciled=True`, exit `0`.
  - Clean-room run: `4,424` ran, `14` skipped, `0` failures, `0` errors.
  - Verification rule: the local standing bar (scoped tests per change, secrets scan, full fleet/clean-room gate) is authoritative; hosted GitHub Actions `Tests` CI is advisory only.
- **Fleet & root channel (`VERIFIED`):**
  - `10/10` VLAN 50 NUC nodes online and reachable by machine-id.
  - `freetalon-node-console.service` active on `10/10` nodes; idle temps `31–56 °C`; disks `1–8%`.
  - Root-channel `capture-framebuffer` op verified live on `freetalon-9c00` (exact SHA-256 match between node report and returned PNG artifact).
- **Compute & web infrastructure (`VERIFIED`):**
  - `seeker7` (RTX 3090, 24 GB): persistent 300 W power limit via systemd, 100% fan, and 85 °C / 90 °C screening thermal guards in code.
  - `seeker88` (RTX 3060 Ti, 8 GB): disk at `13%` (685.3 GB Docker build cache reclaimed 2026-12-30); `inertiald.com` and `/ghmcp/health` returning HTTP `200`.
- **Two-agent repo bridge (`VERIFIED END-TO-END`):**
  - `ghmcp` bridge verified live on read (`200`) and write (`201`); work ledger aligned exclusively on branch `agent-ledger` (`ledger/tasks/`, `ledger/responses/`).

---

## Unproven Product Criteria, Open Gaps & Broken Legs

| Area | Status | Verified Reality (2026-12-30) |
|---|---|---|
| Headline tenant criterion | **UNMET** | No tenant runs unattended without Stewbert babysitting. |
| Capability metric | **NOT MEASURED** | *Unplanned interventions per 100 project-hours* defined Nov 30; zero instruments or recorded data points. |
| E5 live proof | **NOT MET (`0/6` scored)** | Scorer `INCONCLUSIVE` labelling (`802ba6e`) is proven, but live draws (`idx 162–167`) all closed `INCONCLUSIVE` (`scored=false`) due to serving-pool pace (~1.40 tok/s vs. 900s timeouts) and stale `9c2c` RPC legs with no health watchdog. |
| W4 Slice C re-measure | **CLOSED (2026-12-31)** | Task B `n=12` at `a0cbfef`: `12/12` COMPLETED, `17/17` every run, zero mislabels. |
| Survival proofs | **NOT BUILT / NOT RUN** | No runnable gate or pass/fail artifact exists. |
| Clean-install gate | **NOT BUILT / NOT RUN** | No runnable clean-install gate exists (distinct from the working clean-room unit-suite gate). |
| CHIRP peer observability | **LANDED IN CODE (`d458bbd`); DEPLOY OPEN** | Read-only local socket + `--chirp-peers` CLI + gossip counters landed on `main` (`d458bbd`); node bundle deploy remains open. |
| Finance assessment leg | **FIXED + PROVEN (2026-12-31)** | `price_pull` fixed (per-symbol isolation + tagged Yahoo fallback; `1,224` rows / `24` symbols through `2026-12-30`, tests `77/77`). |
| `inertiald.com` intent return path | **RECOVERED; CRON FRESHNESS OPEN** | `dashboard_intent_poller` recovered (heartbeat state file + flock fix; round-trip intents proven both directions); only cron-freshness wiring remains open. |

---

## Done (Major Landings on `main` Since 2026-11-30)

- **Verdict layer & `QUEUE W` (`W1`–`W4`, up to `a0cbfef`):** Deterministic evidence decides `FAIL`/`PARTIAL`; process endings cap at terminal `INCONCLUSIVE`; run-wide replan cap across branches; scoped blocked closure; package-pinned clause denominator; W3 replan grounding/steering; W4 Slices A–B (`declared-implements` union + verdict seam on process-terminal `PARTIAL`).
- **Root channel (Slices 0–4) & Checkout-sync (`S1`):** Signed `kind=node-admin` bundles with publisher-mirrored validation, reverse rollback compensation, strict `pool-rpc` system-unit template, `capture-framebuffer` (console `3.32`), NTP render + provisioning assets born current, and signed git-bundle node checkout sync.
- **Fleet jobs & pool proxy (`QUEUE V` Slices A–E):** Capacity/telemetry contracts, quantized resource offers, pinned runner admission arithmetic, claim leases/fencing, active sweeper failover/reroute, drain/shed/force-reroute, shared `placement_score` + server-steered routing + dynamic concurrency derating, authenticated pool proxy (`E1`), node-runnable tool-loop exam payload (`E2`–`E4`), and `E5` slice 1 scorer `INCONCLUSIVE` labelling.
- **CHIRP & Derived Fleet View (`QUEUE T` + CHIRP Slices 1–4):** Signed peer gossip, derived field view v3 calibrated to live fleet signal, and CHIRP v2 codec/sampler/listener/console wiring.
- **Tool-loop harness (`QUEUE S`, additive):** `ToolLoopRunner` with six fixed tools, token budgeter, deterministic compaction, machinery-executed contract probes, refusal/breaker controls, and OpenAI-compatible pool transport.
- **Planner hardening & localized recovery:** Flag-gated localized recovery (default OFF), bounded re-plan briefs, landed-clause carry-forward, unittest module grounding + monotone freeze, replay-first trace harness v1.
- **Install front door & default model:** `install.sh`, `install.ps1`, `freetalon/installpath/` (QR bootstrap + LAN module server), dashboard QR card, and `bms2-s22` adopted as default model across product, screening, and content.

---

## Doing

- **T-001 (`api.py`), T-002 (docs), T-003 (`judge.py` -> `judging/`):** All LANDED on `main` (`64e67b9`, `0fff609`, and post-`daf32bd` merge).
- **T-004 (`loop.py` -> `looping/`):** `READY_FOR_REVIEW` on `dev/ledger-T-004` (PR #25).
- **T-005 (`planner.py` -> `planning/`):** Full 28,596-line AST inventory and 12-module map posted in `ledger/responses/T-005.md`.
- **W4 Slice C re-measure:** CLOSED 2026-12-31 02:52 PT (Task B `n=12` at `a0cbfef`: `12/12` COMPLETED, `17/17` every run, zero mislabels).

---

## Blocked / Hardware & Security Open Items

- **Serving pool stability (blocking E5 live proof):** Slow pool pace (~1.40 tok/s vs. 900s timeouts) and stale `9c2c` RPC legs with no health watchdog.
- **`seeker7` hardware & disk:** Recurred `CPU 2 Bank 5` MCE on `2026-12-29` sync-flood reboot; disk at `86%` (`742G/916G`); resident serving pool not yet wrapped by thermal watchdog.
- **Fleet node `792b`:** Load-thermal cooling path check open.
- **Bridge & credential hardening:** `ghmcp` currently runs on an account-wide OAuth token and binds `0.0.0.0:8790` (fine-grained single-repo PAT migration open); cliff-edge gates remain primarily prompt-level plus runtime approval prompts on select tool classes.

---

## Next

1. Review and land `T-004` (`loop.py` -> `looping/`, PR #25) and ship `T-005` (`planner.py` -> `planning/`).
2. Unblock serving-pool health/pace (RPC leg watchdog) and complete `E5` live proof.
3. Close remaining ops wiring: `dashboard_intent_poller` cron-freshness check and CHIRP (`d458bbd`) node bundle deploy.
4. Build missing product gates & instrumentation: capability-metric instrumentation (*unplanned interventions per 100 project-hours*), runnable survival proofs, and clean-install gate.
