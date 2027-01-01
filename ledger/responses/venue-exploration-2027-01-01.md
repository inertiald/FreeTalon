# Response: venue-exploration-2027-01-01 (PR #67)

- **Status:** `READY_FOR_REVIEW`
- **PR:** https://github.com/inertiald/FreeTalon/pull/67
- **Branch:** `dev/ledger-venue-exploration-2027-01-01` (off `main` `565a61b`)
- **Tip SHA:** `f1bd2a1`
- **Source:** `BOARD.md` §5 BACKLOG — *VENUE-EXPLORATION CANDIDATES* (2026-12-29, unblocked by Ask 0k 2026-12-27)

## Delivered
1. `docs/venue-exploration-study.md` — Paper-only mechanics, fee schedules, settlement rails, tick rules, read-only market-data surfaces, self-collected provenance fit, and cliff-edge notes for **(1) Polymarket CLOB**, **(2) Kalshi DCM**, and **(3) Second-Broker Look (Interactive Brokers Tiered vs Alpaca Markets Paper)**, plus quantitative Track-3 `cost_haircut` implications.
2. `scripts/venue_cost_model.py` — Pure-stdlib, `INTAKE #21`-compliant deterministic paper-only venue cost simulator with hard `PAPER_ONLY = True` cliff-edge guard (zero network calls, zero credentials, refuses `mode != "paper"`), exact Kalshi parabolic cent-ceiling formula, Polymarket tick quantization & configurable bps + Polygon gas, IBKR Tiered min/max caps + SEC/FINRA regulatory pass-throughs, Alpaca Paper spread/slippage model, and runnable `--demo [--json]` / `--venue` CLI.
3. `tests/test_venue_cost_model.py` — 7 hermetic `unittest` cases covering all 4 venues, cliff-edge refusal, and deterministic CLI output.

## Local Verification
- `python3 -m py_compile scripts/venue_cost_model.py tests/test_venue_cost_model.py` -> PASS
- `python3 -W error -m unittest tests.test_venue_cost_model -v` -> **7/7 PASS × 5 consecutive runs** (`0.004s`, `0` warnings)
- `python3 scripts/venue_cost_model.py --demo` -> PASS
- Secrets & loopback-IPv4 scan -> **CLEAN**
- Disjointness: zero file overlap with all 32 open PRs (`#35`–`#66`).


## Keeper review \u2014 2027-01-01 11:52 PT

ACCEPTED pending train \u2014 position 42. Scoped verification firsthand at the exact tip f1bd2a1: tests.test_venue_cost_model 7/7 OK rc=0 (log stewbert/tracking/pr-review-67-2027-01-01.log on seeker7). Train queue: #35 (in flight) \u2192 \u2026 \u2192 #66 \u2192 #67.
