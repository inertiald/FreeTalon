# Clause-Judge Scorer Semantics Decision

**Date:** 2027-01-01  
**Board item:** `BOARD.md` §6 INTAKE (2026-12-29) — *Clause-judge scorer slice*  
**Module:** `freetalon/screening/holdout/clause_scorer.py`

## Decision

The holdout clause-judge scorer adopts the existing deterministic verdict
machinery verbatim rather than inventing parallel judge rules. Every per-clause
state and aggregate criteria verdict maps directly from:

- `freetalon/orchestrator/contract_clauses.py` (`clause_states`,
  `run_contract_probes`, `extract_clauses`)
- `freetalon/screening/failure_visibility.py` (`_probe_verification_pass`,
  `completion_gate`, `verdict_seam_resolution`, `_CRITERIA_VERDICTS`)

### 1. Per-clause state and outcome mapping

| `clause_states` state | Scorer `outcome` | Meaning (grounded in `contract_clauses.py`) |
|---|---|---|
| `verified` | `pass` | All deterministic contract probes for the clause are green and in-scope executing verification nodes satisfy `#96`, `#162` (A1/A2), `#147`, and `W2` (presence-only criteria never grant credit; failed executing verifier vetoes sibling passes; timed-out-only verifiers fall back to passing probes). |
| `waived` | `waived` | Explicitly waived with recorded reason. Non-blocking for aggregate `PASS`, counted separately from `passed` (`waived` counter) so waivers are never silently merged into verified passes. |
| `failed` | `fail` | Any deterministic probe for the clause failed, a clause-exclusive executing verification node failed (`#162` A2 veto), or every in-scope verification node failed without `#147` shared-partial softening. |
| `unverified` | `unverified` | No probe or executing-verifier evidence settled the clause (including `#147` shared-partial failures, `#162` shared-executing-verifier vetoes, or clauses omitted from a partial state map). Absence of evidence is never promoted to `pass`. |

Any unrecognized state string is treated conservatively as `unverified`.

### 2. Aggregate `criteria_verdict` mapping

Aligned with `failure_visibility._CRITERIA_VERDICTS` and
`failure_visibility._probe_verification_pass`:

1. **`total == 0` -> `INCONCLUSIVE`** — an empty clause list never yields `PASS`.
2. **`failed > 0` -> `FAIL`** — any failing clause fails the aggregate criteria
   verdict. Per-clause counts (`passed`, `waived`, `failed`, `unverified`,
   `total`) are always preserved alongside `criteria_verdict` so holdout reports
   show exact partial progress (e.g., `10/12`) instead of hiding it behind a
   binary label.
3. **`failed == 0` and `unverified > 0` -> `INCONCLUSIVE`** — unprobed or
   unverified clauses are never promoted to `PASS`.
4. **`failed == 0` and `unverified == 0` and `total > 0` -> `PASS`** — every
   clause is `verified` or `waived`.

### 3. Plan-status exclusion & seam compatibility

- `plan_status` is excluded as evidence by construction (matching
  `failure_visibility.completion_gate`).
- `ClauseScoreResult.to_verification_result()` emits
  `{"criteria_verdict": ..., "reasons": [...]}` directly compatible with
  `failure_visibility.verdict_seam_resolution(..., verification_pass=...)`.
