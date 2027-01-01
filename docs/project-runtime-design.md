# FreeTalon Project Runtime & First-Tenant Migration Design

**Covers:** `BOARD.md` §6 `INTAKE #23` (Project runtime: build-vs-adopt) and `INTAKE #24` (Collector-as-first-project migration), attacking `PLAN.md` §3 Item 1 (*Headline completion criterion: unattended tenant runs without operator babysitting*).

## 1. Layer Rule Compliance

FreeTalon's product layer (`freetalon/runtime/`) contains **generic mechanisms only**:
- Declarative project contract (`ProjectSpec`)
- Restart-surviving schedule & atomic-JSON durable state (`ProjectStateStore`)
- Crash/orphan recovery (`RECOVERED_INTERRUPTED`)
- Bounded retry with exponential backoff (`RetryPolicy`)
- Runtime-stamped provenance lineage (`ProvenanceStamp`) — stamped by the runtime, never self-certified by workers
- Deterministic post-run declared checks (`DeclaredCheck`, `CheckResult`)
- Honest escalation (`EscalationRecord`) & unplanned-intervention ledger hooks

Domain specifics (such as a market-data collector's symbols, endpoints, or parsing rules) live exclusively inside tenant project definitions outside `freetalon/runtime/`.

## 2. Build-vs-Adopt Decision (`INTAKE #23`)

Evaluated against FreeTalon's constraints: local-only inference, zero mandatory cloud/broker daemons, 10-node VLAN 50 NUC fleet, pure-stdlib Python runtime, deterministic unit tests, and permissions enforced outside the model.

| Mechanism | Candidates Considered | Decision | Rationale |
|---|---|---|---|
| Workflow / schedule supervisor | Temporal, Prefect, Airflow, Celery, **Stdlib Supervisor** | **Build (stdlib)** | External orchestrators require Postgres/Redis/JVM or web-server control planes that violate FreeTalon's minimal NUC footprint and create new babysitting surfaces. A ~400-line atomic-JSON state store + `tick()` loop runs anywhere Python 3.12 runs and is 100% hermetically testable. |
| OS-level process persistence | Custom daemon, **systemd units** | **Adopt (`systemd`)** | `systemd` is already proven on `seeker7` and all 10 fleet nodes (`Restart=on-failure`, journald, boot persistence). `ProjectRuntime.tick()` is driven by a systemd timer or resident service. |
| Durable state | SQLite WAL, **Atomic JSON (`os.replace`)** | **Build (atomic JSON)** | Matches `freetalon/recovery/` and `freetalon/fleet/` conventions; human-inspectable, zero external drivers, crash-safe via temp-file + `fsync` + `os.replace`. Can back onto SQLite later behind `ProjectStateStore` without changing `ProjectRuntime`. |
| Provenance lineage | OpenLineage, **Runtime-stamped `ProvenanceStamp`** | **Build (lightweight)** | OpenLineage assumes a collector backend. Runtime-stamping SHA-256 input/output digests + check outcomes directly in the supervisor guarantees workers cannot forge or blend provenance. |
| Escalation & intervention ledger | PagerDuty/Alertmanager, **Structured JSONL + `capability_metrics` hook** | **Build + Integrate** | Feeds directly into `PLAN.md` §3 Item 2 (*unplanned interventions per 100 project-hours*) without external SaaS dependencies. |
| Permissions / cliff-edge gating | Model prompt rules, **Outside-the-model `cliff_edge.py` + `gates.py`** | **Adopt (in-repo)** | Tenant actions remain bounded by deterministic classifiers outside the model context. |

## 3. Collector-as-First-Project Migration Contract (`INTAKE #24`)

The first unattended tenant migrated from operator-managed cron scripts to FreeTalon product ownership is a periodic data collector:

1. **Contract (`ProjectSpec`):**
   - `schedule_interval_s`: periodic cadence (e.g., daily / weekday interval) with restart-surviving `next_due_at`.
   - `retry_policy`: bounded retries (e.g., `max_attempts=3`, exponential backoff) on transient transport timeouts.
   - `declared_checks`:
     - `completeness`: fraction of expected items collected >= threshold (e.g., `>= 0.95`).
     - `provenance_purity`: zero blended / gap-filled / unauthorized fallback rows unless explicitly declared in the contract.
     - `freshness`: newest record timestamp within the expected window.
2. **Cutover Steps (Cron -> Product Ownership):**
   - **Phase A (Shadow):** Register the collector as a `ProjectSpec` writing to a staging output path alongside the legacy cron; verify `ProvenanceStamp` digests and `declared_checks` match for 3 consecutive cycles.
   - **Phase B (Primary):** Disable the legacy cron entry; enable the `freetalon.runtime` systemd unit owning the collector's `ProjectSpec` and `ProjectStateStore`.
   - **Phase C (Verification):** Inject a simulated kill mid-run (`in_flight_run_id` recovery) and verify automatic resume without duplicate or corrupted state.
3. **Upstream Stall as First Maintenance Exam:**
   - When an upstream source stalls (e.g., repeated HTTP timeouts), the runtime retries up to `max_attempts`, fails the `completeness` declared check, refuses to silently blend unapproved sources, and emits an `EscalationRecord` with `reason="RETRIES_EXHAUSTED"` or `"DECLARED_CHECK_FAILED"` plus full diagnostic metadata.
   - Success criterion for the maintenance exam: the tenant either diagnoses and fixes the source within its contract or escalates honestly with zero silent data blending.
