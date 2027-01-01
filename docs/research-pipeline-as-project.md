# Research-Pipeline-as-Project — Concrete Plan (Consult Series E / INTAKE #26)

**Status:** Design & Phase 1 Generic Runner (`freetalon/experiment_project/`)  
**Board Reference:** `BOARD.md` §5 BACKLOG `#50` / §6 `INTAKE #26` (*Consult Series E — Research-pipeline-as-project*)  
**Layer Rule (`INTAKE #21`):** FreeTalon core supplies generic experiment-project execution, pre-registration sealing, provenance enforcement, evaluation-budget accounting, and tamper-evident verdict recording. Tenant studies (such as an EDGAR 13G/A event study) plug in strictly as declarative configuration and self-collected datasets — FreeTalon core source contains zero domain- or project-specific identifiers.

---

## 1. Problem & Boundary

Running a research experiment as an ad-hoc script fails three ways that recur in autonomous research loops:

1. **Post-hoc drift:** Hypothesis, sample-size floors, or kill lines get relaxed after seeing the outcome.
2. **Silent corpus contamination:** Blended, backfilled, or third-party gap-fill rows slip into a self-collected dataset without invalidating the run (the `INTAKE #28` contamination class).
3. **Unbounded TEST-window spending:** Repeated re-runs consume out-of-sample test power without an enforced evaluation cap, while broken control-gate runs (like a runner window bug) either silently pass or unfairly burn evaluation budget (the Trial #10 class).

Treating a research experiment as a **FreeTalon tenant project** solves all three mechanically outside the model.

---

## 2. What the Tenant Project Declares (`PreRegistrationSpec`)

Before any evaluation executes, the tenant project supplies a declarative, immutable pre-registration record:

| Field | Purpose | Hard Invariant |
|---|---|---|
| `experiment_id` | Stable slug identifying the study (e.g. `event-study-13ga-v1`) | Non-empty identifier |
| `hypothesis` | Falsifiable statement under test | Non-empty plain text |
| `dataset_manifest_sha256` | Expected SHA-256 digest of the frozen input dataset snapshot | Must match live snapshot before scoring |
| `allowed_source_kinds` | Permitted provenance kinds (default `("self_collected",)`) | Rejects `gap-fill`, `backfill`, `third-party`, `blended`, `synthetic`, `external-fallback` |
| `min_sample_size` | Minimum valid observations required for a non-inconclusive verdict | `>= 1` |
| `kill_lines` | Explicit falsification rules (`metric`, `op`, `threshold`) | At least one kill line required |
| `promotion_criteria` | Explicit bar required for paper promotion (`metric`, `op`, `threshold`) | At least one criterion required |
| `max_evaluations` | Hard cap on valid evaluations allowed against the frozen TEST window | `>= 1`; enforced across restarts |
| `mode` | Execution mode | Must be `"paper_only"` (real money is a separate human cliff-edge gate) |

The runtime hashes the canonical JSON serialization of the spec into `registration_sha256` before execution begins.

---

## 3. What the FreeTalon Runtime Supplies (`freetalon/experiment_project/`)

1. **Pre-Registration Freeze:** Seals `preregistration.json` with its deterministic `registration_sha256` prior to running the study callable.
2. **Dataset & Provenance Gate:** Verifies the live `DatasetSnapshot` SHA-256 against `dataset_manifest_sha256` and audits every row's `source_kind` against `allowed_source_kinds` and the forbidden blended/gap-fill token set. Any mismatch or forbidden row halts scoring and records `VOID_CONTROL_FAIL`.
3. **Control-Gate Discipline (Zero-Budget Voiding):** Runs declared `control_checks` (e.g. window-boundary integrity, bit-for-bit control reproduction). If any control check fails, the run terminates as `VOID_CONTROL_FAIL` with `consumes_evaluation = False` — preserving the TEST-window evaluation budget just like Trial #10's control gate.
4. **Deterministic Verdict Precedence:**
   - Control check failure or provenance/hash violation → **`VOID_CONTROL_FAIL`** (`consumes_evaluation = False`)
   - `sample_size < min_sample_size` → **`INCONCLUSIVE`** (`consumes_evaluation = True`)
   - Any `kill_lines` rule triggered → **`REJECTED_KILLED`** (`consumes_evaluation = True`)
   - Every `promotion_criteria` rule satisfied → **`PROMOTED_PAPER`** (`consumes_evaluation = True`)
   - Otherwise (no kill line breached, but promotion bar unmet) → **`REJECTED_KILLED`** (`consumes_evaluation = True`)
5. **Cross-Restart Evaluation Budget:** Before executing, `ExperimentProjectRunner` reads the persisted `experiment_ledger.jsonl` and counts prior `consumes_evaluation == True` entries for `experiment_id`. Once `used >= max_evaluations`, further runs are refused with `EvaluationBudgetExhaustedError` — the experiment cannot silently over-spend its TEST window.

---

## 4. Where Promotion & Rejection Are Recorded

Every run writes three durable, restart-surviving artifacts under `<project_dir>/`:

1. **`<project_dir>/runs/<run_id>/preregistration.json`** — frozen spec + `registration_sha256`.
2. **`<project_dir>/runs/<run_id>/verdict.json`** — complete structured outcome (`verdict`, `consumes_evaluation`, `evaluations_used_after`, `breached_kill_lines`, `unmet_promotion_criteria`, `failed_controls`, `provenance_violations`, `metrics`, `readout_markdown`).
3. **`<project_dir>/experiment_ledger.jsonl`** — append-only, atomic-write JSONL ledger where each entry carries `prev_entry_sha256` and `entry_sha256` (SHA-256 over canonical entry JSON). `ExperimentLedger.verify_chain()` detects any retroactive deletion, reorder, or single-byte edit.

### Cliff-Edge Separation
`PROMOTED_PAPER` **only** promotes a candidate to paper tracking / forward observation. Real-money allocation or order placement is never an output of this runner; it remains behind FreeTalon's explicit human approval cliff edge (`freetalon/orchestrator/gates.py` + `cliff_edge.py`).

---

## 5. Worked Tenant Example (Declarative Configuration Only)

A bounded EDGAR 13G/A event study plugs into `ExperimentProjectRunner` purely as tenant data:

- **`experiment_id`:** `edgar-13ga-event-study-v1`
- **`hypothesis`:** Self-collected 13G/A activist threshold crossings exhibit positive post-event cumulative abnormal return net of cost haircut over a 5-trading-day horizon.
- **`allowed_source_kinds`:** `("self_collected",)` (quarantining any `gap-fill` or `third-party` bars).
- **`min_sample_size`:** `50`
- **`kill_lines`:**
  - `net_car_mean <= 0.0` (zero or negative mean net CAR kills the lead)
  - `fdr_q_value >= 0.10` (fails Benjamini-Hochberg false-discovery control)
  - `placebo_shift_p <= 0.05` (fails shifted-date placebo sanity check)
- **`promotion_criteria`:**
  - `net_car_mean >= 0.005`
  - `oos_sharpe >= 0.70`
  - `fdr_q_value < 0.05`
- **`max_evaluations`:** `3`
- **`mode`:** `"paper_only"`

The tenant supplies the self-collected snapshot + statistical callable (e.g., composed from `freetalon/research/event_study.py` and `null_calibration.py`). FreeTalon's runtime handles pre-registration freezing, provenance gating, control-gate voiding, evaluation-budget enforcement, and tamper-evident ledger recording identically for any vertical.
