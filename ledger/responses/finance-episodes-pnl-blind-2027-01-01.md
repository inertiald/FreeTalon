# Finance Tenant — Deterministic Episode Closing & PnL-Blind Cited Assessment (MEGATRON-10)

- **Status:** `READY_FOR_REVIEW`
- **PR:** `#45` (`https://github.com/inertiald/FreeTalon/pull/45`)
- **Branch:** `dev/ledger-finance-episodes-pnl-blind-2027-01-01` (tip `8bd0b5b`, off `main` `ad447d1`)
- **Board source:** `ledger/BOARD.md` §6 INTAKE (2026-12-26, *MEGATRON-10 transcript read — findings filed*, both `DISPATCHABLE (finance tenant, under existing rules)` items)
- **Disjointness:** 100% additive (`freetalon/finance/*` + `tests/test_finance_episodes.py`); zero file overlap with all 18 open PRs (`#25`, `#27`, `#29`–`#44`).

## What Changed
1. **`freetalon/finance/episodes.py`**:
   - Pure-stdlib deterministic episode-closing engine (`EpisodeSpec`, `PriceBar`, `EpisodeEvaluation`, `BatchCloseSummary`, `evaluate_episode`, `evaluate_episodes_batch`).
   - Enforces at least one deterministic exit rule per episode (`max_trading_days`, `max_calendar_days`, `stop_loss_pct`/`stop_loss_price`, `take_profit_pct`/`take_profit_price`).
   - Deterministic bar evaluation precedence: `STOP_LOSS` -> `TAKE_PROFIT` -> `TIME_STOP` (conservative same-bar tie-break).
   - Surfaces missing/empty post-entry price series explicitly as `UNRESOLVED_SERIES` with diagnostic text instead of leaving episodes silently open.
2. **`freetalon/finance/assessment.py`**:
   - Enforces the PnL-blind invariant (*"the LLM never sees its own PnL"*): `FORBIDDEN_PNL_KEYS`, recursive `strip_pnl_context()`, `assert_pnl_blind_prompt()` raising `PnLLeakError`, and `build_pnl_blind_assessment_prompt()`.
   - Deterministic verbatim filing-span citation audit (`FilingSpan`, `CitedClaim`, `verify_cited_claims()`).
3. **`freetalon/finance/__init__.py` & `__main__.py`**:
   - Public exports + runnable CLI (`python3 -m freetalon.finance close-episodes|check-prompt`).
4. **`tests/test_finance_episodes.py`**:
   - 7 hermetic `unittest` cases covering all closing rules, conservative tie-break, `UNRESOLVED_SERIES` & validation guards, batch Markdown/JSON output, recursive PnL stripping & `PnLLeakError`, verbatim citation verification/rejection, and CLI round-trips.

## Verification
- `python3 -m py_compile` on all 5 files: **PASS**.
- `python3 -W error -m unittest tests.test_finance_episodes -v`: **7/7 PASS x 5 consecutive runs** (`~0.32s/run`, zero warnings).
- Hosted GitHub Actions `Tests` CI is advisory only; ready for Stewbert's local standing bar / fleet gate.
