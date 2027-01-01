# Venue-Exploration Study (Paper-Only Mechanics, Fees & Data Access)

- **Status:** Paper-only mechanics study (`BOARD.md` §5 BACKLOG — *VENUE-EXPLORATION CANDIDATES*, unblocked by Ask 0k resolution 2026-12-27)
- **Scope & Cliff-Edge Boundary:** **Mechanics, fee math, settlement, and read-only data access ONLY.** No accounts created, no wallets or brokerages funded, no API keys provisioned, and no live orders placed. Any transition from paper study to live capital remains a hard cliff edge requiring (a) a pre-registered, Track-3-validated model and (b) Pat's explicit approval.
- **Layer Rule (`INTAKE #21`):** This document and its companion simulator (`scripts/venue_cost_model.py`) live outside `freetalon/` core so the product remains 100% generic.

---

## 1. Executive Comparison Matrix

| Dimension | 1. Polymarket (CLOB) | 2. Kalshi (DCM) | 3a. Interactive Brokers (IBKR) | 3b. Alpaca Markets (Paper/Equities) |
|---|---|---|---|---|
| **Instrument Class** | Binary event contracts (`$0.00` / `$1.00` USDC) | CFTC-regulated binary event contracts (`$0.00` / `$1.00` USD) | Equities, ETFs, options, futures, FX | US equities, ETFs, options (paper + live) |
| **Settlement & Rail** | Polygon PoS (CTF ERC-1155 + USDC.e), UMA optimistic oracle | Centralized USD clearinghouse (KalshiEX / CFTC DCM) | T+1 NSCC/DTCC USD brokerage clearing | T+1 NSCC/DTCC USD brokerage clearing |
| **Tick / Price Domain** | `$0.01` standard (`$0.001` on select markets), `p in (0, 1)` | `$0.01` (`1c`–`99c`), `p in (0, 1)` | `$0.01` (`>= $1.00`), `$0.0001` sub-dollar | `$0.01` (`>= $1.00`), `$0.0001` sub-dollar |
| **Fee Mechanics** | Historically `0 bps` maker/taker on most CLOB markets; configurable per-market fee schedule (bps on notional/profit) + Polygon gas on chain settlement | Quadratic parabolic taker fee `ceil(0.07 * C * P * (1 - P))` (peaks at `1.75c`/contract at `P = 0.50`); maker fee lower or `0.0175 * C * P * (1 - P)` depending on series | Tiered: `$0.0035/share` (`$0.35` min, `1%` max of trade value) + pass-through SEC/FINRA/exchange fees; Fixed: `$0.005/share` (`$1.00` min) | `$0` commission on US equities/ETFs; spread + slippage + SEC/FINRA regulatory pass-through on sells |
| **Read-Only Market Data** | Public Gamma API (events/markets) + CLOB REST/WS order book & trades (no auth required for reads) | Public Trade API v2 REST (`/markets`, `/orderbook`, `/trades`, `/candlesticks`) + WS (no auth for public market metadata; RSA-PSS key for private/WS) | TWS / IB Gateway / Client Portal API (requires funded/paper account + market-data subscriptions for live SIP/exchange feeds) | REST/WS Market Data API (IEX free tier; SIP paid tier; dedicated paper-trading API key) |
| **Self-Collected Provenance Fit** | High — public append-only orderbook/trade snapshots with explicit `source="polymarket-clob"` | High — public regulated exchange endpoints with explicit `source="kalshi-api"` | Medium — requires local IB Gateway session; exchange fee entitlements restrict redistribution | High for paper prototyping — clean REST/WS bars; IEX-only free feed is a subset of consolidated SIP |
| **Primary Operational Risk** | US jurisdiction geo-restriction on live trading; UMA oracle dispute tail risk; thin-book slippage | Parabolic fee drag at `P ~ 0.50` (`~3.5%` round-trip taker at midpoint); per-market position limits; CFTC event-category constraints | IB Gateway 24h session re-auth / 2FA friction; PDT rule (`<$25k` margin); borrow/locate fees on shorts | Payment-for-order-flow / execution quality vs IBKR; PDT rule on margin accounts; no futures/FX |

---

## 2. Venue Deep Dives

### 2.1 Polymarket (Binary Event CLOB)

- **Contract Mechanics:** Outcome shares (`YES` / `NO`) trade on a central limit order book (CLOB) backed by Conditional Token Framework (CTF) collateral on Polygon. Buying `Q` shares of `YES` at price `P` locks `Q * P` USDC; resolution to `YES` pays `Q * $1.00` (profit `Q * (1 - P)`), while resolution to `NO` pays `$0`. Early exit before resolution is a standard CLOB sell at `P_exit`.
- **Fee & Friction Structure:**
  - Standard CLOB markets have historically operated at `0 bps` maker / `0 bps` taker, though the protocol supports per-market `fee_rate_bps` (parameterized in `scripts/venue_cost_model.py` so research backtests never assume permanent zero fees).
  - Effective trading cost is dominated by **bid-ask spread + book-depth slippage** on thin event books (often `1–4c` wide, i.e., `200–800 bps` at `P = 0.50`), plus minor Polygon gas on on-chain mint/merge/redeem operations.
- **Data Access (Read-Only):**
  - Gamma API (`markets`, `events`, resolution metadata) and CLOB REST/WebSocket (`book`, `midpoint`, `prices-history`, `trades`) are publicly readable without credentials, making Polymarket straightforward to ingest into a self-collected, provenance-stamped corpus (`source="polymarket-clob"`).
- **Cliff-Edge / Compliance Notes:**
  - Direct live trading is geo-restricted for US persons under Polymarket's terms of service; any live-capital path would require Pat's explicit legal/jurisdictional review. Paper-only read-only market-data study carries zero custody or order-routing exposure.

### 2.2 Kalshi (CFTC-Regulated Event Exchange)

- **Contract Mechanics:** US-regulated Designated Contract Market (DCM) listing binary event contracts (`YES` / `NO`, `$0.01`–`$0.99`, `$1.00` payout at settlement) across economics (CPI, Fed rate decisions), weather, politics, and financials.
- **Fee & Friction Structure:**
  - Kalshi's standard taker fee is quadratic in price and rounded up to the nearest cent:
    `fee_usd = ceil_cent(coeff * contracts * P * (1 - P))`
    where standard taker `coeff = 0.07` (and maker `coeff = 0.0175` on maker-fee series, or `0.0` on zero-maker series).
  - **Key quantitative consequence:** At `P = 0.50`, a single-leg taker entry costs `$0.0175`/contract (`3.5%` of `$0.50` notional); a full taker round-trip at `P = 0.50` costs `$0.035`/contract (`7.0%` of notional) **before spread**. Near the tails (`P = 0.10` or `P = 0.90`), the fee drops to `$0.0063`/contract (`6.3%` on `$0.10` notional, `0.7%` on `$0.90` notional).
  - Therefore, **passive limit (maker) execution or hold-to-settlement** is essential for any strategy whose expected edge is `< 400 bps` near midpoint.
- **Data Access (Read-Only):**
  - Trade API v2 exposes public REST endpoints for series, events, markets, orderbooks, and historical candlesticks; authenticated WebSocket streams use RSA-PSS signed headers.
  - Regulated settlement rules and explicit ticker schemas make Kalshi an ideal secondary event-market corpus (`source="kalshi-api"`).

### 2.3 Second-Broker Look (Equities / ETFs / Options)

Evaluating two realistic programmatic second-broker candidates alongside the existing Robinhood read-only export path:

1. **Interactive Brokers (IBKR — Tiered Pricing):**
   - **Strengths:** Institutional execution quality (direct SMART routing, no PFOF on IBKR Pro), broad asset coverage (US/global equities, ETFs, options, futures, FX), dedicated paper-trading account mirroring live APIs, low margin rates.
   - **Fee Model:** US Equities Tiered = `$0.0035/share` (`$0.35` minimum per order, capped at `1.0%` of trade value) plus regulatory pass-throughs (SEC Section 31 fee on sells, FINRA TAF `$0.000166/share` capped at `$8.30`). For a `$1,000` trade of 10 shares at `$100`, commission is `$0.35` (`3.5 bps` per leg, `7 bps` round-trip) — orders of magnitude tighter than event-market spreads.
   - **Operational Friction:** Requires running local IB Gateway or Client Portal Gateway (Java daemon) with periodic interactive 2FA session refresh; live SIP data requires paid exchange subscriptions.
2. **Alpaca Markets (Paper-First REST/WS API):**
   - **Strengths:** Pure HTTPS REST + WebSocket API (no Java gateway daemon, clean Linux/systemd ergonomics), instant free paper-trading environment with simulated fills, `$0` commission on US equities/ETFs.
   - **Fee Model:** `$0` explicit commission; real economic cost is **bid-ask spread + market-impact slippage + regulatory pass-throughs on sells**.
   - **Operational Friction:** Free market-data tier is IEX-only (a small fraction of US equity volume, introducing bar/volume discrepancy vs consolidated SIP); US equities/options only (no futures/FX).

---

## 3. Quantitative Cost-Haircut Implications for Track 3 Research

Using `scripts/venue_cost_model.py`, every candidate strategy entering `freetalon/research` Track 3 (`cost_haircut` gate) should be evaluated with the **venue-native** cost model rather than a flat generic bps assumption:

1. **Midpoint Event Contracts (`P = 0.50`, 100 contracts, 1-cent half-spread):**
   - **Kalshi (taker both legs):** `$3.50` fees + `$2.00` spread = `$5.50` friction on `$50.00` notional (**`1,100 bps`** round-trip breakeven edge).
   - **Kalshi (maker entry, hold to settlement):** `$0.44` fee (or `$0` on zero-maker series) + `$0` exit fee = **`~88 bps`** (or `0 bps`) explicit fee drag.
   - **Polymarket (`0 bps` fee, `1c` half-spread, `$0.02` gas):** `$2.02` friction on `$50.00` notional (**`404 bps`** round-trip breakeven edge).
2. **Liquid US Equities (`$100` stock, 20 shares = `$2,000` notional, `2 bps` half-spread):**
   - **IBKR Tiered:** `$0.70` commissions + `~$0.06` reg fees + `$0.80` spread = `$1.56` (**`7.8 bps`** round-trip breakeven edge).
   - **Alpaca Paper:** `$0` commission + `~$0.06` reg fees + `$0.80` spread = `$0.86` (**`4.3 bps`** round-trip breakeven edge).

---

## 4. Recommended Next Steps (Paper-Only, Zero Cliff-Edge Crossings)

1. **Immediate (Paper-Only, No Credentials):** Wire `scripts/venue_cost_model.py` outputs as the explicit `cost_haircut` input when evaluating Track-3 research hypotheses across equities vs event-contract venues.
2. **Data-Access Prototyping (Read-Only):** Build provenance-stamped public read-only collectors (`source="polymarket-clob"`, `source="kalshi-api"`) on top of the generic Project Runtime (`freetalon/runtime/`) once PR #54 lands, keeping all corpora strictly isolated from `nasdaq-api` equities bars.
3. **Second-Broker Paper Selection:** Prefer **Alpaca Paper** for headless systemd REST/WS prototyping ergonomics and **IBKR Pro** if/when multi-asset (futures/options) or institutional SMART execution quality becomes a validated requirement — both gated behind Pat's explicit approval before any account creation or funding.
