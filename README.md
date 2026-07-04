# Momentum Strategy Studio

A full-stack trading-strategy workbench: a rule-based momentum / high-tight-flag screener over a NASDAQ/NYSE universe, and an event-driven backtesting engine that replays trades day-by-day on an animated candlestick chart. Electron desktop shell, Next.js UI, FastAPI backend, data from `yfinance`.

> **Add a demo here.** This is the kind of project that's much easier to judge from a 10-second GIF than a paragraph of text — drop one in showing the animated trade replay (play/pause/scrub through a backtest with buy/sell markers appearing on the chart) and it belongs right at the top of this README.

## What it does

**Screener** — scans a universe of ~4,000 NASDAQ/NYSE tickers for a specific momentum + consolidation pattern ("high tight flag"-style): a sharp ADR-normalized move, followed by a tight low-volume consolidation, scored against a 6-criterion checklist into a 0–100 confidence score.

**Backtester** — takes a ticker and a date range, replays it day-by-day through a three-state trade state machine (no position → pattern forming → in a trade), sizes each position by fixed fractional risk, and reports standard performance metrics (Sharpe, max drawdown, profit factor, win rate) alongside a full trade log.

**Visual replay** — the backtest isn't just a metrics dump. Results stream back to an interactive Plotly candlestick chart with playback controls (play/pause/scrub/speed), so you can watch the strategy's exact reasoning: when the pattern was detected, when it entered, where the stop was, when it exited.

**Watchlists & analytics** — save tickers into watchlists, pull sector/volume/price analytics, and browse everything from a desktop Electron shell around the same Next.js UI used in the browser.

## Architecture

```
Electron shell  ─┐
                  ├─►  Next.js UI (app router)  ──HTTP/SSE/WebSocket──►  FastAPI backend  ──►  yfinance
Browser (dev)   ─┘        │                                                  │
                           ▼                                                  ▼
                   Plotly candlestick replay                      screener / backtest engine
                                                                    + file-based persistence
                                                                     (watchlists, cache JSON)
```

- **Frontend**: Next.js (app router) + Tailwind, deployed either as a normal dev server or loaded inside an Electron `BrowserWindow`. Electron tries dev server ports 3000–3004 in sequence, then falls back to loading a built bundle.
- **Backend**: FastAPI, organized as `api/` (routers only) → `services/` (domain logic: momentum detection, consolidation detection, market data) → `models/` (Pydantic schemas), with a thin `app/factory.py` assembling the app and `app/settings.py` reading environment overrides.
- **Data**: everything comes from `yfinance` (free, delayed, unauthenticated) — no paid market-data vendor, no API keys.
- **Persistence**: watchlists and screener results are cached to flat JSON files on disk (`backend/watchlist.json`, `backend/screener_cache.json`, etc. — gitignored, regenerated at runtime). There's no database.

## Screener methodology

The screener looks for a momentum burst followed by a controlled pause, evaluated as six criteria and combined into a confidence score (`criteria_met / 6 × 100`); a symbol is flagged as a pattern match once at least 4 of 6 are satisfied:

1. **Large move** — a price move of at least 3× the 20-day Average Daily Range (ADR) within the last ~30 days, located by scanning for the highest-scoring recent breakout window (not just "first move found") with a strong recency bias and volume-surge confirmation.
2–3. **Consolidation** — after the move, a ≥3-day low-volatility, low-volume base: range and volume must stay below the levels seen during the move itself, price must hold above its 50-day SMA throughout, and it can't drift more than one ADR from where consolidation started.
4. **Trend filter** — current price above the 50-day SMA.
5. **ADR band** — 20-day ADR between 3% and 20% (filters out both dead stocks and pure noise/"barcode" tickers).
6. **Liquidity + anomaly check** — average dollar volume over the last 20 days above $1M, *and* no extreme single-day volume spikes (Z-score > 3) that would suggest a one-off news event rather than a real base.

All of this is computed directly from OHLCV bars with pandas/numpy — moving averages, rolling ADR, linear regression R² for trend "orderliness," and z-scored volume anomalies. No machine learning is involved.

## Backtesting engine

`enhanced_backtest_strategy.py` runs an event-driven, day-by-day simulation rather than a vectorized backtest:

- **Three-state machine** per ticker: `NOT_IN_TRADE` → `IN_PROGRESS` (pattern detected, watching for a valid breakout entry) → `BOUGHT` (position open, managed until exit). This mirrors exactly what the screener would have flagged on that historical day, so the backtest can't "cheat" by seeing the future.
- **Position sizing** — fixed fractional risk: `shares = (equity × 1%) / (entry_price − stop_price)`, capped by available cash. Every trade risks about the same fraction of the account regardless of the ticker's volatility.
- **Exits** — stop-loss, pattern invalidation, and a forced auto-sell at the final candle of the backtest window (so open positions aren't just dropped from the P&L).
- **Metrics** — annualized Sharpe ratio (from daily returns, 252-trading-day convention), max drawdown, profit factor, win rate, average win/loss, and a full equity curve, plus a multi-symbol mode that aggregates trades across many tickers into one combined report.
- **Replay data** — every simulated day is emitted as a frame (OHLCV + trading state + momentum/consolidation flags + any trade events), which is what powers the animated chart on the frontend.

## Real-time streaming architecture

Long-running work (screening thousands of tickers, backtesting) is streamed rather than returned as one blocking response:

- **Server-Sent Events** (`POST /backtest/momentum/stream`, `screen_momentum_stream`) push incremental progress and partial results as they're computed.
- **Polling job endpoints** (`POST /backtest/momentum/progress` + `GET /backtest/progress/{job_id}`) support longer multi-symbol runs where a persistent connection isn't practical.
- **WebSocket log console** (`WS /ws/logs`, plus an SSE fallback at `GET /logs/stream`) streams backend log lines to the frontend in real time, with a leveled, thread-safe logging layer (`logging_manager.py`) sitting behind it.

## Getting started

**Requirements**: Python 3.10+, Node.js 18+.

```bash
# Backend
cd backend
pip install -r requirements.txt
uvicorn app.factory:create_app --reload --host 0.0.0.0 --port 8000
# (or on Windows: ../start_backend.bat)

# Frontend (separate terminal)
cd frontend
npm install
npm run dev
# expects the backend at http://localhost:8000
```

**Electron (optional desktop shell)**:
```bash
cd electron
npm install
npm run start
```

Environment overrides (CORS, cache TTLs, timeouts, file paths) go in `backend/.env` — see `backend/README.md` for the full list.

### Key endpoints
- `GET /ticker/{symbol}` — OHLCV + basic stats for one symbol
- `POST /screen_momentum`, `POST /screen_momentum_stream` — run the screener over the universe (or a custom symbol list)
- `GET /analyze/momentum_pattern/{symbol}` — single-symbol pattern breakdown with chart
- `POST /backtest/momentum`, `POST /backtest/momentum/stream`, `POST /backtest/momentum/progress`, `GET /backtest/progress/{job_id}`, `POST /backtest/multi-symbol`
- `GET /logs`, `DELETE /logs`, `GET /logs/stream`, `WS /ws/logs`
- `GET /watchlists`, `POST /watchlists`, `POST /watchlists/{id}/symbols`, `DELETE /watchlists/{id}/symbols/{symbol}`, `DELETE /watchlists/{id}`

## Repo layout

```
backend/
  app/            factory.py (create_app), settings.py (env config)
  api/            FastAPI routers only — ticker, screeners, analytics, backtests, watchlists, logs, strategies
  services/       domain logic — momentum detection, consolidation detection, universe loading, market data
  models/         Pydantic schemas
  repos/          file-based repositories (watchlists)
  strategies/     pluggable strategy definitions
  data/           universe.csv — the NASDAQ/NYSE ticker list the screener scans
  enhanced_backtest_strategy.py   the event-driven backtest engine (state machine, sizing, metrics, replay frames)
  main.py         original monolithic FastAPI app; some legacy endpoints and the universe loader still live here
                  and are imported by the newer modular routers during the ongoing migration to app/factory.py
frontend/
  app/            Next.js app-router pages (screeners, backtest, watchlists, analytics, settings, strategies)
  components/     Smooth30DayScroller (the animated Plotly replay chart), StockChart, TickerChart, watchlist/dropdown UI
electron/         Electron main process + preload script (desktop shell around the Next.js frontend)
```

## Limitations (read before you judge the strategy)

Being direct about what this is *not*, because that's more useful than pretending otherwise:

- **It's rule-based technical analysis, not machine learning.** Every criterion above is a hand-tuned threshold on moving averages, ADR, volume z-scores, and R². There's no learned model, no feature importance, no cross-validation — this is a screener/backtester, not a predictive system.
- **No transaction costs modeled.** No slippage, no commissions, no bid-ask spread. Real fills would be worse than what the backtest reports, especially on lower-liquidity names that pass the $1M dollar-volume filter but aren't genuinely deep.
- **No walk-forward or statistical-significance testing.** Thresholds (3× ADR, 4-of-6 criteria, 1% risk, etc.) were chosen by hand, not fit or validated out-of-sample across market regimes. There's no permutation testing, no bootstrap confidence intervals on the Sharpe ratio, nothing that would separate a real edge from noise over a small number of historical trades.
- **yfinance-only data.** Free, delayed, unauthenticated, and occasionally inconsistent (survivorship bias in the ticker universe, adjusted-close quirks around splits/dividends, rate limiting on bulk requests). No point-in-time fundamentals, no corporate-actions feed, nothing institutional-grade.
- **Single-asset position sizing, no portfolio-level risk.** Each backtest sizes a trade against total equity independently; there's no correlation-aware sizing, no max-concurrent-positions cap tested under stress, no sector concentration limits.

If you're evaluating this as a research artifact: treat it as a working demonstration of screener design, event-driven backtest architecture, and real-time full-stack plumbing (FastAPI + SSE/WebSocket + Next.js + Electron) — not as evidence of a tradeable edge.

## Related work

This sits in the same space as open-source screener/backtester projects built around `backtrader`, `vectorbt`, or `zipline` — the main differences here are the day-by-day state-machine replay (rather than a vectorized backtest) and the live animated chart it's built to feed.
