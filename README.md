# HedgeFund_Sav — Indian Equity Intelligence Terminal

A Bloomberg-style research terminal for Indian equities (NSE). It's a FastAPI analytics backend with a Next.js frontend. It covers live prices and charts, technical, fundamental and quant analytics, macro and cross-asset dashboards, options and volatility tools, risk, portfolio optimisation, backtesting, news, and ML price forecasts (Google TimesFM).

> **Research and education tool. It isn't investment advice.** The portfolio and trades are paper-only, and no orders are ever sent to a broker.

---

## Quick start

```bash
git clone https://github.com/Savarnya1403/HedgeFund_Sav.git
cd HedgeFund_Sav
./start.sh            # creates .venv (Python 3.11), installs deps, starts everything
```

| Service | URL | Notes |
|---|---|---|
| Frontend | http://localhost:3002 | Next.js 16 |
| Backend API | http://localhost:8001 | FastAPI · interactive docs at `/docs` |
| Health / data status | http://localhost:8001/health | data-store size, NSE status, Yahoo rate-limit status, cache stats |
| TimesFM service | http://localhost:8002 | optional ML forecasting service |

**Requirements:** Python **3.10–3.12** (3.11 recommended; the pinned numpy/scipy don't build on 3.13+), and Node 18+.
TimesFM pulls in PyTorch and downloads a ~800 MB model on first use. To skip it, run `WITH_TIMESFM=0 ./start.sh`.

<details>
<summary>Manual start</summary>

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r backend/requirements.txt
.venv/bin/pip install -r backend/requirements-timesfm.txt   # optional
(cd backend && ../.venv/bin/python -m uvicorn main:app --port 8001) &
(cd backend && ../.venv/bin/python timesfm_service.py) &     # optional, port 8002
(cd frontend && npm install && PORT=3002 npm run dev)
```
</details>

---

## What is live, what is computed, what is simulated

Every number in the app belongs to one of five categories:

| Label | Meaning |
|---|---|
| 🟢 **Live** | Pulled from a market or data source and refreshed continuously while the app runs |
| 🔵 **Computed from live data** | A real model or statistic (technicals, regimes, VaR, Sharpe…) calculated on live or historical prices |
| 🟡 **Modelled / simulated** | A synthetic output from a model. It's anchored to live inputs, but it isn't observed market data |
| ⚪ **Static** | Hard-coded reference data that doesn't update by itself |
| 🔴 **Unavailable here** | Needs NSE's website APIs, which block automated/server clients (see [NSE limitations](#nse-limitations)) |

### 🟢 Live data

| Data | Source | Freshness |
|---|---|---|
| Stock prices, OHLCV, 52-week ranges (~120 NSE stocks: NIFTY 50, Next 50, PSUs) | Yahoo Finance (via `yfinance`) | Hot set (NIFTY 50 and indices) refreshed every **60 s** in market hours; everything else refreshed when viewed (≤60 s) plus a full sweep every 10 min. Yahoo's NSE quotes can lag the exchange by up to ~15 min. |
| Indices: NIFTY 50, SENSEX, BANK NIFTY, NIFTY IT, India VIX, sector indices | Yahoo Finance | same as above |
| Streaming price ticker (SSE `/api/stream/prices`, WebSocket `/ws/live`) | in-memory store | pushed every 5 s |
| Global macro: S&P 500, Nasdaq, FTSE, DAX, Nikkei, Hang Seng…; crude, gold, silver, copper, gas, ags; USD/INR and other FX; US Treasury yields; BTC/ETH; credit ETFs; shipping proxies | Yahoo Finance | same as above |
| Fundamentals (P/E, P/B, ROE, margins, growth, debt, EPS, sector) and financial statements | Yahoo Finance `quoteSummary` / `Ticker.info` | cached 6 h (on disk) |
| Analyst ratings, recommendation trends, price targets, upgrades/downgrades | Yahoo Finance | cached 6 h |
| Earnings history and dates, ex-dividend dates | Yahoo Finance | cached 6 h |
| Institutional/insider holdings breakdown | Yahoo Finance | cached 6 h |
| Company and market news, sentiment-tagged | Google News RSS, Economic Times, The Hindu Business | 2–30 min |
| Geopolitical news (globe page) | BBC, NYT, Al Jazeera, SCMP, NHK, TASS RSS | 30 min |
| India GDP / CPI / macro series | World Bank API | cached |
| Google search-interest trends | Google Trends (`pytrends`) | on demand |
| TimesFM price forecasts | Google **TimesFM 2.5 (200M)** run locally on live price history | cached 15 min |

### 🔵 Computed from live data (real models on real prices)

These are analytics, not observations, but the inputs are real.

- **Technicals:** RSI, MACD, Bollinger, ATR, ADX, Stochastic, OBV, VWAP, Ichimoku, Supertrend, Fibonacci, pivots, volume profile, candlestick patterns, Wyckoff/Elliott heuristics, support/resistance, chart-pattern detection
- **Screeners:** gainers/losers, momentum, mean-reversion, breakout, volume surge, advanced screens (GARP, deep value, quality compounders, low-vol, dividend, golden cross, 52-week breakout, magic formula)
- **Quant:** market/volatility regimes (HMM / Markov), GARCH, factor model (Fama-French-style), Kelly sizing, mean-reversion (OU), adaptive strategy, pairs trading (cointegration, Kalman), correlations, Sharpe/Sortino, seasonality, repeating patterns, sector rotation, arbitrage scan
- **Risk:** historical / parametric / Monte-Carlo VaR & CVaR, GARCH vol, stress tests, drawdowns, beta
- **Portfolio:** mean-variance (Markowitz), risk parity, Black-Litterman optimisation; attribution
- **Backtesting:** event-driven backtests and walk-forward tests on historical prices
- **Deep fundamentals:** Piotroski F-score, Altman Z, Beneish M, DCF, DuPont, ROIC vs WACC (WACC is *estimated* as 6.5% + β × 6%)
- **Recommendations and "multi-agent" analysis:** rule-based scoring that combines technical, fundamental, macro and risk signals. It's deterministic code, not an LLM.
- **Fear & Greed index:** built from India VIX and NIFTY momentum
- **Microstructure proxies (order flow, "dark pool", liquidity):** estimated from **daily OHLCV** using the tick rule, Amihud, Roll, and Corwin-Schultz spreads. They are statistical *proxies*. India has no public tick or dark-pool data.
- **FII sector flow:** a *proxy* based on the price performance of sector leaders, **not** the actual FII flow report

### 🟡 Modelled / simulated

| Feature | What's simulated | What's live |
|---|---|---|
| **Volatility Surface** (`/vol-surface`) | The strike × expiry IV grid comes from a parametric SVI-style smile and term structure | ATM vol anchor: **India VIX** (live NIFTY 30-day implied vol) for NIFTY. For stocks it's 30-day realised vol × the market's current implied/realised ratio (India VIX ÷ NIFTY HV30). Vol rank and percentile use 1 year of real history. |
| **Options page** when NSE is unreachable (always, on most servers) | A **theoretical chain**: Black-Scholes prices, IVs and Greeks on the same smile. Expiries follow NSE's schedule (NIFTY weekly on Tuesdays; monthly on the last Tuesday). The page shows a "THEORETICAL CHAIN (MODEL)" banner. | Spot price and ATM vol anchor |
| **Options strategy builder** (`/strategy`) | Payoff diagrams and Greeks for multi-leg strategies use Black-Scholes | Spot and vol inputs |
| **Monte-Carlo price paths**, Monte-Carlo VaR, efficient-frontier random portfolios | Random simulations (seeded GBM / bootstrap) | Calibrated to real returns and volatility |
| **Paper trading portfolio** (`/api/portfolio`) | Simulated ₹1 Cr account. It's held in memory and resets when the backend restarts. | Fill prices use live quotes |

### ⚪ Static reference data (hard-coded; doesn't update itself)

- **Mutual-fund holdings** ("MF intelligence"): a fixed snapshot of top holdings for major funds
- **RBI MPC, GST Council, and US FOMC dates** in the calendar: a hard-coded schedule (**ends Oct 2026, needs updating**); some dates are approximate
- **Historical event studies** (COVID crash, demonetisation, …): fixed event dates; the price reactions are computed live
- Stock universe, sector mapping, company names, and the list of known pairs

### 🔴 Unavailable here (NSE APIs) {#nse-limitations}

`nseindia.com` blocks automated and server clients (HTTP 403). The app does **not** try to get around this. It fails fast: a circuit breaker stops retrying for 10 minutes, so pages never hang. These features show "unavailable" or fall back as described:

| Feature | Behaviour without NSE |
|---|---|
| Live option chain, OI, OI change, volume, PCR, max pain, OI build-up/unwinding | Theoretical chain on the Options page; OI-based fields show `n/a` |
| FII/DII provisional cash flows | Shows "unavailable". *(Before this README, the app silently showed **hard-coded fake numbers** here; that was removed.)* |
| Bulk and block deals | Shows "unavailable" |
| Corporate actions from NSE | Ex-dividend dates fall back to Yahoo (NIFTY 50) |
| IPO calendar, F&O futures data, NSE circulars and reports | Shows "unavailable" |
| Delivery %, VWAP and circuit limits on the quote | Omitted. The rest of the quote is live from Yahoo. |

If you run the app somewhere NSE does allow (some residential Indian networks), these endpoints start returning live data automatically. `/health` shows `"nse": {"available": true|false}`.

---

## Pages

| Route | What it does | Data |
|---|---|---|
| `/` , `/home` | Market overview: indices, breadth, Fear & Greed, sector spotlight, movers, news | 🟢🔵 |
| `/dashboard` | Single-stock terminal: chart, technicals, analysis, news, analysts | 🟢🔵 |
| `/stock/[symbol]` | Stock detail with options widgets | 🟢🔵 (options 🔴) |
| `/screener`, `/screener/advanced` | Technical and fundamental screens | 🔵 |
| `/sectors` | Sector heatmap | 🟢🔵 |
| `/compare` | Two-stock comparison | 🔵 |
| `/patterns`, `/volume` | Chart patterns, volume scanner | 🔵 |
| `/quant` | Regimes, factor model, Kelly, mean reversion | 🔵 |
| `/pairs` | Pairs trading (cointegration, z-score) | 🔵 |
| `/risk` | VaR, GARCH, stress tests | 🔵🟡 |
| `/optimizer` | Portfolio optimisation | 🔵🟡 |
| `/backtest` | Strategy backtester | 🔵 |
| `/fundamental` | Deep fundamentals (Piotroski, Altman, DCF…) | 🟢🔵 |
| `/recommend` | Rule-based buy/sell/hold recommendations | 🔵 |
| `/macro` | Global macro, yield curve, cross-asset momentum, regime | 🟢🔵 |
| `/institutional` | FII/DII, deals, holdings, MF intelligence | 🔴 ⚪ 🟢 (holdings) |
| `/alternative` | Economic data, Google Trends, sentiment | 🟢🔵 |
| `/orderflow` | Order-flow, dark-pool and liquidity *proxies* | 🔵 |
| `/options` | Options analytics | 🟡 (🔴 live chain) |
| `/vol-surface` | Volatility surface | 🟡 anchored to 🟢 India VIX |
| `/strategy` | Options strategy builder | 🟡 |
| `/timesfm` | ML price forecasts (TimesFM 2.5) | 🟢 model output |
| `/news`, `/globe` | Market and geopolitical news | 🟢 |
| `/calendar` | Earnings, dividends, expiries, policy events | 🟢 ⚪ |

---

## Architecture and performance

```
Next.js (3002) ──/api/backend proxy──▶ FastAPI (8001) ──▶ yahoo_store ──▶ Yahoo Finance (yfinance)
                                          │   │                └─ disk snapshot  backend/.cache/
                                          │   ├─ response_cache (stale-while-revalidate)
                                          │   ├─ nse_gate (circuit breaker) ──▶ nseindia.com
                                          │   └─ RSS / World Bank / Google Trends
                                          └──▶ TimesFM service (8002, optional)
```

How it stays fast:

- **`backend/yahoo_store.py`**: one shared in-memory store of 5 years of daily bars (weekly and monthly bars are resampled from it) for ~190 tickers. It's bulk-loaded in parallel at startup (about 4 s), saved to disk so restarts are instant, and refreshed in the background. `yfinance.Ticker.history()` is patched so every analytics module reads from it, which turns roughly 1 s network calls into roughly 2 ms lookups. Yahoo JSON APIs (`quoteSummary`, `Ticker.info`) are cached on disk, and the last good copy is served if Yahoo rate-limits.
- **`backend/response_cache.py`**: a stale-while-revalidate cache for `GET /api/*`. Freshness is set per endpoint: 10–30 s for prices, up to 1 h for fundamentals. About 100 endpoints are pre-warmed at startup, so first page loads are cache hits. Add `?nocache=1` to force a live computation.
- **`backend/nse_gate.py`**: one circuit breaker for all NSE calls. They used to block for 15–45 s each.
- Blocking work runs off the event loop, so one slow request can't stall the others.

Typical latency after warm-up: **<50 ms** for most endpoints, and **<2.5 s** for the slowest cold paths (TimesFM batch, dividend calendar). Before this rework, 64 of 91 endpoints took more than 3 s and 36 timed out after 90 s.

## Operational notes

- **Yahoo rate limits:** Yahoo throttles bursts per IP. The app backs off for 2 minutes and keeps serving the stored prices and cached fundamentals, so every page still loads; `/health` shows `yahoo_rate_limited`. Data that has never been fetched (e.g. the Yahoo dividend fallback on a fresh install) fills in once the limit lifts. Restarting the backend repeatedly in a short time can trigger this, which is one reason the disk snapshot exists.
- **Ticker changes:** old symbols are remapped automatically: ZOMATO→ETERNAL, TATAMOTORS→TMPV, LTIM→LTM, MAZAGON→MAZDOCK, NALCO→NATIONALUM, HPCL→HINDPETRO, MM→M&M.
- **Market hours:** the backend knows NSE hours (IST 09:15–15:30, Mon–Fri) and refreshes faster while the market is open.
- **Deploy:** `Procfile`, `nixpacks.toml` and `railway.json` deploy the backend to Railway. Set `NEXT_PUBLIC_BACKEND_URL` on the frontend host to point at it.

## Project layout

```
backend/
  main.py                  FastAPI app (~175 endpoints)
  yahoo_store.py           shared market-data store, yfinance patch, Yahoo JSON cache
  response_cache.py        stale-while-revalidate HTTP cache + pre-warmer
  nse_gate.py              NSE circuit breaker
  model_options.py         theoretical option chain (used when NSE is unavailable)
  vol_surface.py           vol surface, Black-Scholes, strategy payoffs
  options_engine.py, derivatives_analytics.py, quant_models.py, risk_engine.py,
  portfolio_optimizer.py, backtesting_engine.py, advanced_technicals.py,
  fundamental_deep.py, screener_advanced.py, macro_engine.py, institutional.py,
  alternative_data.py, economic_calendar.py, order_flow.py, analytics.py, recommendation.py
  timesfm_service.py       TimesFM forecasting microservice (port 8002)
frontend/                  Next.js app (app router), pages under frontend/app/*
start.sh                   one-command local start
```
