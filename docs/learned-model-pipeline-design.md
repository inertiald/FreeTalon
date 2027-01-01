# Learned-Model Research Pipeline — Design Slice (Three Tracks)

**Status:** Phase 1 Design + Pure-Stdlib Reference Implementation  
**Origin:** `BOARD.md` §6 INTAKE (`2026-12-29`, *Learned-model pipeline — three tracks*) & `goal-freetalon-learned-model-development`  
**Layer Rule:** Generic statistical & classical-ML evaluation mechanisms live in `freetalon/research/`. Domain-specific feeds, tickers, EDGAR filings, and OSINT signals plug in purely as data.

---

## 1. Motivation & Standing Constraints

FreeTalon's North Star finance tenant already has self-collected market/OSINT feeds, deterministic episode closing, and PnL-blind cited assessment, but lacked the three-track classical-ML research pipeline needed to discover, test, and calibrate candidate signals before any promotion:

1. **No lookahead by construction:** Every signal timestamp `t_signal` is aligned strictly to observations with `t >= t_signal` (entry at the first bar at or after `t_signal`, exit at horizon `h` bars later). Pre-event estimation windows end strictly before `t_signal - buffer`.
2. **Self-collected provenance only:** All input rows carry a provenance tag; blended, gap-filled, or third-party rows (`gap-fill`, `backfill`, `third-party`, `blended`, `synthetic`, `yahoo-finance`) are rejected before any statistic is computed.
3. **Antagonistic testing before promotion:** A candidate signal is promoted to paper-shadow status (`PROMOTE_PAPER`) **only** after surviving:
   - Synthetic null calibration (empirical p-value below pre-registered alpha across deterministic shuffled/block-bootstrap null worlds),
   - Placebo-shifted timestamp check (shifting signals backward/forward into random non-event timestamps must not reproduce the effect),
   - Purged walk-forward out-of-sample split with an embargo gap (OOS mean return positive and sign-consistent with IS),
   - Transaction-cost haircut survival (net mean return remains positive after round-trip bps deduction).
4. **Paper-only boundary:** This pipeline produces research verdicts (`PROMOTE_PAPER` / `REJECT`). It never places orders, touches live accounts, or bypasses the live-money promotion ladder.

---

## 2. Three-Track Architecture

### Track 1 — Rapid Event/Signal Association Mining (`freetalon/research/association.py`)
- **Inputs:** Self-collected `SeriesPoint` price/return series per entity + `SignalEvent` rows (`signal_id`, `entity`, `timestamp_s`, `direction`, `provenance`).
- **Alignment:** For each signal event and each requested bar horizon `h`, finds the first bar at `t >= timestamp_s` (entry) and bar `idx + h` (exit), computing signed forward return `direction * (exit / entry - 1.0)`.
- **Statistics:** Sample size `n`, mean return, std, hit rate, information ratio, one-sample t-statistic, deterministic seeded sign-flip/permutation two-sided p-value, and Benjamini-Hochberg FDR `q_value` across all tested `(signal_id, horizon)` pairs.

### Track 2 — Rigorous Event Study Engine (`freetalon/research/event_study.py`)
- **Inputs:** `EventStudySpec` (pre-registered `estimation_bars`, `pre_event_gap_bars`, `event_pre_bars`, `event_post_bars`, `min_estimation_bars`, `dedupe_window_bars`) with canonical `spec_sha256()`.
- **Model:** Fits a pre-event OLS market model (`r_i = alpha + beta * r_m`) strictly on `[t0 - pre_event_gap - estimation_bars, t0 - pre_event_gap)` (zero overlap with the event window). Falls back to mean-adjusted abnormal returns when no benchmark series is supplied.
- **Outputs:** Per-event Cumulative Abnormal Return (`CAR`), overlapping-event cluster deduplication, cross-sectional `mean_car`, `std_car`, `t_stat`, and `hit_rate` in `EventStudyReport`.

### Track 3 — Synthetic Null Calibration & Antagonistic Gate (`freetalon/research/null_calibration.py`)
- **Null Worlds:** Generates `n_worlds` deterministic seeded null worlds via circular/block timestamp shifts of signal timestamps across each entity's valid bar index range (preserving signal cadence and return autocorrelation while destroying true event alignment).
- **Calibration:** Computes empirical one-sided p-value `(1 + count(null_stat >= observed_stat)) / (n_worlds + 1)` and `null_p95` ceiling.
- **Antagonistic Gate (`evaluate_antagonistic_gate`):** Enforces five hard checks (`min_samples`, `null_calibration`, `placebo_shift`, `walk_forward_oos`, `cost_haircut`) and emits a machine-readable `AntagonisticGateResult` with per-check reasons and `PROMOTE_PAPER` or `REJECT`.

---

## 3. Verification Strategy

- Pure Python stdlib (zero third-party runtime dependencies).
- Hermetic `unittest` suite (`tests/test_research_pipeline.py`) covering:
  - Strict provenance rejection of blended/gap-fill rows,
  - Track 1 no-lookahead alignment + Benjamini-Hochberg FDR q-value monotonicity,
  - Track 2 pre-event OLS market-model alpha/beta recovery & CAR accuracy on synthetic known-alpha events + overlapping-event clustering guard,
  - Track 3 synthetic null calibration rejecting pure noise and promoting a genuine planted signal,
  - Antagonistic gate rejecting placebo-leaking, cost-fragile, or OOS-inverting signals,
  - Runnable CLI (`python3 -m freetalon.research calibrate --demo`).
