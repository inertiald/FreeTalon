# FreeTalon Layer-Boundary Classification Method & Worked Inventory

- **Status:** Adopted baseline (reconciled against `main` `d38f96c`, `2027-01-01`)
- **Board traceability:** `BOARD.md` §6 `INTAKE #21` (Adopted product plan & layer rule) and `INTAKE #22` (Boundary & inventory — Consult Series A)
- **Automated enforcement:** `freetalon/layer_boundary.py` (`python3 -m freetalon.layer_boundary audit --strict`)

---

## 1. The Layer Rule (Standing Product Invariant)

FreeTalon is a **generic local-first autonomous workforce platform**. Domain workloads (finance, ECU reverse-engineering, content pipelines, research studies, personal websites) are **tenants**, not product core.

- **Layer Test:** FreeTalon `product_core` source imports **zero** tenant-specific terms, broker/venue names, site-specific hostnames, or operator-private workspace paths.
- **Dependency Direction (strict DAG):**
  - `product_core` -> stdlib + approved baseline deps + `product_core` only.
  - `adapter` -> `product_core` (and stdlib / approved baseline deps).
  - `workload_artifact` -> `product_core` / `adapter` contracts (data, schemas, tenant configs; never imported by `product_core`).
  - `operator_tooling` -> `product_core` / `adapter` (verification gates, screening harnesses, deployment scripts; never imported by `product_core`).
  - `experiment` -> `product_core` / `adapter` / `operator_tooling` (isolated proofs, benchmarks, ablations; never imported by `product_core`).

---

## 2. Five-Class Classification Method

Every component (in-repo package, script, or off-repo service) is assigned exactly one class by applying the decision tree below in order:

1. **`experiment`** — Exists solely to measure, ablate, calibrate, or prove a hypothesis or model variant; removing it does not break product execution or operator deployment.
   - *Evidence test:* Can a fresh user run FreeTalon end-to-end without this file? Yes, and its primary output is a measurement, benchmark, or calibration score.
2. **`operator_tooling`** — Exists to build, gate, screen, deploy, or maintain the repository or a specific lab/fleet installation (CI workflows, screening drivers, clean-room/survival gates, checkout-sync, bridge/poller ops scripts).
   - *Evidence test:* Used by the operator/keeper/CI to verify, ship, or administer FreeTalon rather than called by the autonomous loop at runtime for a user goal.
3. **`workload_artifact`** — Tenant-specific data, feeds, strategies, site code, or domain-private jobs (e.g., `price_pull`, EDGAR filings corpus, paper-trading books, `inertiald.com` web app).
   - *Evidence test:* Names a specific tenant domain, external venue/feed, or personal deployment that another FreeTalon user would not share.
4. **`adapter`** — A domain-shaped tool surface or vertical plug-in that translates a class of external workload (finance paper-book primitives, ECU CAN/tune primitives, media/content generation, external browser/OSINT/research connectors) into generic `product_core` contracts (tools, gates, provenance).
   - *Evidence test:* Implements domain-typed tools or vertical UX on top of `product_core`, and can be disabled or swapped without altering the loop, planner, judge, fleet scheduler, or pairing protocol.
5. **`product_core`** — Generic, domain-agnostic autonomous workforce machinery: intake, planning, execution, measurement, judging, localized recovery, experiment memory, approval gates, fleet scheduling, pairing/gossip/CHIRP, provisioning, node recovery, install pathway, and core API/CLI.
   - *Evidence test:* Needed by *every* vertical (finance, ECU, software engineering, ops) and contains zero tenant-specific imports or host hardwiring.

### Disposition Rule for Unclassifiable Components

- Any new or moved module without an explicit rule resolves to **`unclassified`**.
- **Never default to `product_core`.** Under `--strict`, `unclassified` fails the layer audit immediately.
- **Resolution path:** Either (a) add an explicit rule in `freetalon/layer_boundary.py` and this inventory with evidence for its class, (b) split mixed core+tenant code so the generic mechanism lives in `product_core` and the domain bindings move to `adapter` or a tenant workspace, or (c) archive/remove dead code.

---

## 3. Counterexample Stress-Tests

| Counterexample | Naive Class | Correct Class | Why the Method Holds |
|---|---|---|---|
| `freetalon/orchestrator/finance.py` & `ecu.py` | `product_core` (lives in `orchestrator/`) | `adapter` | Both implement worked-example vertical tool surfaces (paper-only finance, simulated ECU). Keeping them classified as `adapter` ensures `product_core` modules never import finance/ECU internals while preserving existing import paths. |
| `freetalon/content/*` | `product_core` (lives in `freetalon/`) | `adapter` | Media/video/plate-blur pipeline is a vertical content-generation adapter, not generic loop machinery. |
| `freetalon/screening/*` | `product_core` | `operator_tooling` | Screening, holdout rendering, thermal wrappers, and failure-visibility scoring are evaluation/release harnesses for FreeTalon itself, not runtime dependencies of a user's tenant project. |
| `freetalon/orchestrator/calibration/*` | `product_core` | `experiment` | Gate calibration fixtures, mutation suites, and calibration runners measure gate accuracy; the runtime loop does not import them. |
| `scripts/survival_proof_gate.py` & `scripts/clean_install_gate.py` | `product_core` | `operator_tooling` | Executable completion gates that verify product health; they invoke `product_core` from the outside. |
| `freetalon/recovery/product_gates.py` | `operator_tooling` | `product_core` | Library of reusable integrity/install/atomic-state checks importable by both CLI self-checks and external gate scripts; zero lab hostnames. |
| `price_pull` (off-repo `seeker7`) | `adapter` | `workload_artifact` | Finance-tenant Nasdaq/Yahoo market data collector; lives with the finance project, never in FreeTalon source. |
| `ghmcp` & `dashboard_intent_poller` (off-repo) | `product_core` | `operator_tooling` | Lab-specific co-owner bridge and site intent poller; candidate for a separate versioned tools repo, not FreeTalon core. |

---

## 4. Worked Inventory (Grounded at `main` `d38f96c`)

### 4.1 In-Repo Python Packages & Top-Level Modules

| Component Path | Class | Evidence / Rationale |
|---|---|---|
| `freetalon/__init__.py`, `api.py`, `audit.py`, `bootstrap.py`, `cli.py`, `config.py`, `docker_manager.py`, `hardware.py`, `hive.py`, `inference.py`, `jsonutil.py`, `layer_boundary.py`, `model_fit.py`, `security.py`, `training.py` | `product_core` | Generic runtime entrypoints, config, hardware/model-fit discovery, security, audit, and layer-boundary enforcement. |
| `freetalon/orchestrator/{__init__,branches,capability_metrics,chunked_emission,contract_clauses,critic,dag,escalation,executor,fleet_jobs,gates,grounding,intake,judge,lineage,llm_guards,localized_recovery,loop,measure,memory,models,planner,prompts,replay_harness,repo_index,research,run_store,sandbox,scoped_edits,stagnation,state_store,substitutions,tool_loop,tool_registry,tool_scaffolder}.py` | `product_core` | Domain-agnostic autonomous loop, planner, judge, tool-loop, gates, memory, and fleet-jobs scheduler. |
| `freetalon/orchestrator/judging/*`, `looping/*`, `planning/*` | `product_core` | Modularized judge, loop, and planner packages (`T-003`, `T-004`, `T-005`). |
| `freetalon/orchestrator/claws/*` | `product_core` | Generic infrastructure claws (fleet, hypervisor, network) with zero tenant hardwiring. |
| `freetalon/orchestrator/finance.py`, `freetalon/orchestrator/ecu.py` | `adapter` | Worked-example vertical tool adapters (paper-only finance, simulated ECU); isolated from `product_core` imports. |
| `freetalon/orchestrator/calibration/*` | `experiment` | Gate calibration fixtures, mutation harness, and calibration runner. |
| `freetalon/fleet/*` | `product_core` | Generic cluster quorum/config replication and EdgeSwitch management drivers. |
| `freetalon/pairing/*` | `product_core` | Generic node pairing store/server, CHIRP v2 gossip, signed update bundles, and node console. |
| `freetalon/provisioning/*` | `product_core` | Generic VLAN/PXE/autoinstall provisioning renderer and boot assets. |
| `freetalon/recovery/*` | `product_core` | Generic boot confirmation, link guardian, NTP, pool RPC/watchdog, and product-gate checks. |
| `freetalon/installpath/*` | `product_core` | Generic QR bootstrap token server and install front-door assets. |
| `freetalon/mesh/*` | `product_core` | Generic local mesh reconnaissance. |
| `freetalon/content/*` | `adapter` | Media/video/photo content-generation vertical adapter. |
| `freetalon/screening/*` | `operator_tooling` | Release/model screening harness, holdout cohort generator/renderer, thermal & host-profile tooling. |
| `dashboard.py`, `orchestrator.py`, `installer.py`, `resource_manager.py`, `claw_browser.py` | `product_core` | Top-level product web UI, orchestrator/installer entrypoints, resource manager, and browser claw. |

### 4.2 In-Repo `scripts/` & Verification Assets

| Component Path | Class | Evidence / Rationale |
|---|---|---|
| `scripts/check_trusted_dependencies.py`, `scripts/clean_install_gate.py`, `scripts/survival_proof_gate.py`, `scripts/fleet_checkout_sync.py`, `scripts/build_checkout_sync_inputs.py`, `scripts/collect_results.py`, `scripts/replay_harness.py`, `scripts/rpc_wedge_capture.py`, `scripts/screening_*`, `scripts/ship_*`, `scripts/git-hooks/*` | `operator_tooling` | Operator release gates, screening wrappers, checkout sync, and diagnostic capture scripts. |
| `scripts/benchmark_hive.py`, `scripts/build_gate_calibration_fixtures.py`, `scripts/fleet_claw_proof.py`, `scripts/fleet_exam_toolloop.py` | `experiment` | Benchmarks, calibration fixture builders, and exam/proof runners. |

### 4.3 Off-Repo Surfaces (from `BOARD.md` §1 & §7)

| Surface / Host | Class | Evidence / Disposition |
|---|---|---|
| `price_pull`, EDGAR 13G/A corpus, paper-trading books (`seeker7` finance workspace) | `workload_artifact` | Finance tenant workload; stays outside `inertiald/FreeTalon`. |
| `inertiald.com` web app & `@inertiald/design-system` (`seeker88`) | `workload_artifact` | InertialD site tenant; stays in its own repository. |
| `ghmcp` (`seeker88`), `dashboard_intent_poller` (`seeker7`), dashboard pusher/sampler (`seeker7` -> `seeker88`), `freetalon-workspace/tools/*train*` & `cleanroom-gate.sh` | `operator_tooling` | Lab/co-owner ops plumbing; keep outside `product_core` (candidate for a dedicated versioned ops-tools repo; tested patch handoffs via `agent-ledger`). |
| `TRACKER.md`, `stewbert/tracking/*.md`, `goals/*/GOAL.md` (`Muse` / `seeker7`) | `operator_tooling` | Project-management & diagnosis records; mirrored sanitized to `agent-ledger` (`ledger/BOARD.md`, `ledger/context/`). |
