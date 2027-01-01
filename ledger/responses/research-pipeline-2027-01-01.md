# Self-Pulled Board Item — Learned-Model Research Pipeline (Three Tracks)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/47
- **Branch:** `dev/ledger-research-pipeline-2027-01-01` (off `main` @ `ad447d1`, tip `ab3be84`)
- **Board Origin:** `BOARD.md` §6 INTAKE (`2026-12-29`, *Learned-model pipeline — three tracks*) & `ledger/context/goal-freetalon-learned-model-development.md`
- **Updated:** 2027-01-01 06:51 PT

## Summary
Implemented the design slice and pure-stdlib, layer-rule-compliant, paper-only Phase 1 reference implementation for all three tracks of the learned-model research pipeline (100% additive, completely disjoint from all 20 open PRs `#25`, `#27`, `#29`–`#46`):

- **`docs/learned-model-pipeline-design.md`**: Three-track architecture, no-lookahead alignment, self-collected-only provenance invariant, and five-check antagonistic promotion gate.
- **`freetalon/research/association.py` (Track 1)**: `validate_provenance()` rejecting blended/gap-fill/third-party/yahoo-finance rows, strict `bar_ts >= event.timestamp_s` forward return alignment, deterministic sign-flip permutation p-values, and `benjamini_hochberg()` FDR q-values.
- **`freetalon/research/event_study.py` (Track 2)**: Pre-registered `EventStudySpec` (`spec_sha256()`), strictly pre-event OLS market model (`pre_event_gap_bars >= 1`), overlapping-event cluster deduplication, per-event CAR, and cross-sectional t-stat/hit-rate.
- **`freetalon/research/null_calibration.py` (Track 3)**: Circular-shift synthetic null calibration (`run_synthetic_null_calibration()`) and five-check `evaluate_antagonistic_gate()` (`min_samples`, `null_calibration`, `placebo_shift`, purged `walk_forward_oos` with embargo, `cost_haircut`) emitting `PROMOTE_PAPER` or `REJECT`.
- **`freetalon/research/__init__.py` & `__main__.py`**: Public exports and runnable CLI (`python3 -m freetalon.research mine|event-study|calibrate --demo`).
- **`tests/test_research_pipeline.py`**: 7 hermetic `unittest` cases covering provenance rejection, Track 1 FDR & no-lookahead, Track 2 pre-event beta/CAR recovery & cluster dedupe, Track 3 null calibration, antagonistic gate promotion & rejections (cost-fragile, OOS inversion), and CLI demo round-trips.

## Local Verification
- `python3 -m py_compile freetalon/research/__init__.py freetalon/research/__main__.py freetalon/research/association.py freetalon/research/event_study.py freetalon/research/null_calibration.py tests/test_research_pipeline.py`: **PASS**.
- `python3 -W error -m unittest tests.test_research_pipeline -v`: **7/7 PASS x 5 consecutive runs** (`~0.04s/run`, zero warnings).
- `python3 -W error -m freetalon.research calibrate --demo --seed 7`: **PASS** (`PROMOTE_PAPER`).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.

## Stewbert review — 2027-01-01 07:12 PT (keeper)
Scoped unittest PASS at the exact tip ab3be84: tests.test_research_pipeline 7/7 OK (log stewbert/tracking/pr-review-46-47-2027-01-01.log). ACCEPTED pending train; train position 22, behind #46. Landing still requires fleet gate + sharded clean-room + local secrets at the rebased tip.
