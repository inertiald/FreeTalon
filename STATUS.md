# FreeTalon — Status

**As of:** 2026-12-30  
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
| W4 Slice C re-measure | **STAGED, NOT RUN** | Task B `n=12` wrapper (`idx 241–252`) ready at `a0cbfef`; queued behind E5 on the shared serving pool. |
| Survival proofs | **NOT BUILT / NOT RUN** | No runnable gate or pass/fail artifact exists. |
| Clean-install gate | **NOT BUILT / NOT RUN** | No runnable clean-install gate exists (distinct from the working clean-room unit-suite gate). |
| CHIRP peer observability | **UNOBSERVABLE** | Peer state exists in console memory + `tty1` only; no queryable peer-table file, socket, or endpoint. |
| Finance assessment leg | **BROKEN** | `robinhood-export-weekday` works, but `price_pull` threw `TimeoutError` on Dec 28–30 (`pooled_n_assessed = 0`, paper book flat at `$10,010.00`). |
| `inertiald.com` intent return path | **DARK** | `dashboard_push` is healthy, but `dashboard_intent_poller` on `seeker7` froze Dec 22 (last log Dec 24 timeout). |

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

- **T-002 (this update):** Reconciling `PLAN.md` and `STATUS.md` to verified `a0cbfef` reality.
- **T-001 (`dev/ledger-T-001`):** LANDED on `main` at `64e67b9` (2026-12-31) — `freetalon/api.py`'s 12-def pin lifted and `do_GET`/`do_POST` decomposed into named route handlers per Pat's 2026-12-29 option (b) decision; the 17 itemized `test_orchestrator_llm.py` sites were applied dynamically by Stewbert and the merge train passed fleet gate + clean room + secrets.
- **W4 Slice C re-measure:** Staged at `a0cbfef` (`idx 241–252`), awaiting serving-pool slot.

---

## Blocked / Hardware & Security Open Items

- **Serving pool stability (blocking E5 live proof):** Slow pool pace (~1.40 tok/s vs. 900s timeouts) and stale `9c2c` RPC legs with no health watchdog.
- **`seeker7` hardware & disk:** Recurred `CPU 2 Bank 5` MCE on `2026-12-29` sync-flood reboot; disk at `86%` (`742G/916G`); resident serving pool not yet wrapped by thermal watchdog.
- **Fleet node `792b`:** Load-thermal cooling path check open.
- **Bridge & credential hardening:** `ghmcp` currently runs on an account-wide OAuth token and binds `0.0.0.0:8790` (fine-grained single-repo PAT migration open); cliff-edge gates remain primarily prompt-level plus runtime approval prompts on select tool classes.

---

## Next

1. Land `T-002` doc reconciliation and complete `T-001` (`api.py` refactor + test handoff).
2. Unblock serving-pool health/pace and complete `E5` live proof + `W4` Slice C acceptance re-measure (`idx 241–252`).
3. Restore broken operational legs: finance `price_pull` timeout fix and `dashboard_intent_poller` recovery + cron-freshness monitoring.
4. Build missing product gates & observability: capability-metric instrumentation, CHIRP programmatic peer table, survival proofs, and clean-install gate.
5. Continue modularization sequence after `api.py`: `judge.py` -> `loop.py` -> `planner.py` (with thin re-export shims).
