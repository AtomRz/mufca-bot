# MUFCA Bot [AtomDC] v5.29.0

A Discord trading signal bot for Gate.io (Spot & Futures). Scans BTC/USDT and ETH/USDT (and any custom pairs) across 1h and 4h timeframes, fires signals with adaptive TP/SL, and tracks trade outcomes.

---

## Features

- **Dual-track signals** — A-track (Andean Oscillator + MFI K-means) and U-track (UT Bot)
- **HTF Bias filter** — longs only in daily bull market, shorts only in daily bear market (cached 5 min)
- **FRAMA channel** — fractal adaptive MA for trend direction and SL reference
- **Per-timeframe CHOP filter** — 1h: 55, 4h: 61.8 (configurable via `!chop` or the web dashboard)
- **Fake breakout & liquidity sweep filters**
- **Adaptive TP (two-level)** — self-learning from historical MFE with hybrid regime-aware logic:
  - ≥10 signals in current regime → uses regime-specific percentile
  - 5–9 signals → blends regime + general history with discount
  - <5 signals → uses all history with exit-type weighting (TP=1.0, SL_after_TP1=0.8, SL=0.6, cancelled=0.4)
  - ATR cap (2×ATR max) to prevent unrealistic targets
  - **TP1** — pure statistical percentile (no R:R cap), target for closing 50% of the position
  - **TP2** — same distribution but with a minimum R:R 1.5 cap, target for the remaining 50%
- **Adaptive SL** — based on historical MAE of winning trades: 85th percentile of true MAE (price went against the trade but recovered without hitting stop) + a small buffer; falls back to the opposite FRAMA line when there isn't enough history
- **SL after TP1** — once TP1 hits, SL moves to a configurable fraction of the entry→TP1 distance: breakeven (0%), quarter (25%), half (50%, current default), or three-quarter (75%), selectable live from the web dashboard (`tp1_sl_mode.json`) with no restart needed. The same fraction-based formula (`TP1_SL_MODE_FRACTIONS`) is shared by the live path and the backtest, so `!tp1sim` can compare all four against real history without a separate simulation engine
- **TP hit-rate auto-adjust (`TP_AUTO_ADJUST`)** — feedback loop that nudges the TP percentile up/down based on recent real hit-rate vs. target
- **Aggressive / Safe TP modes** — 75th vs 50th percentile, switchable via `!tpconfig mode`
- **On-chain module** — Etherscan (exchange ETH wallet in/outflows) + CoinGecko (Fear & Greed, BTC dominance), refresh interval configurable (15m/30m/1h, default 1h) from the web dashboard; adjusts confidence score, TP/SL multipliers and leverage. Fully optional — disabled automatically if API keys aren't set
- **Derivatives module (futures only)** — funding rate + open interest bias from Gate.io itself (no external API), refresh interval configurable (15m/30m/1h, default 15m — funding/OI move faster than on-chain within a single trading timeframe); extreme funding rate is read as a contrarian signal (crowd one-sided), rising/falling OI as new positioning building/unwinding, scaled by how far OI moved past `OI_DELTA_THRESHOLD`. Combines with on-chain bias with a hard cap on the resulting TP/SL multiplier so the two sources can't compound into an extreme neither would produce alone. On by default; toggle from the web dashboard or `!derivatives`/`!reset_cache`
- **Hurst regime filter** — rolling Hurst exponent (numba-JIT accelerated) as a statistically distinct "second opinion" alongside CHOP: rejects signals when the market is close to a random walk (neither trending nor mean-reverting) regardless of side. **Off by default** — new, opt-in until validated live from the web dashboard's filter toggles
- **Order book spread filter** — live-only gate (order book depth isn't in OHLCV, so unlike every other filter here it can't be backtested — see `spread.py`) against Gate.io's own top-of-book, on both spot and futures. Two relative conditions, not a flat percent-of-price cutoff: spread eating more than `SPREAD_SL_EAT_MAX_PCT` of *this signal's own SL distance*, or spread reading anomalously wide vs. *this pair's own recent rolling median*. **Off by default, but always collecting** — the bot fetches and records the order book every scan tick regardless of the toggle, so the per-pair baseline is already warmed up whenever you decide to switch it on. Preview live with `!spread [pair]` before enabling
- **Volume flow score** — OBV-based, score-based confidence/leverage adjustment
- **Candlestick chart generation (`!chart`)** — dark-themed PNG with FRAMA bands, Bollinger Bands, support/resistance levels, signal arrows, volume panel and K-means MFI panel, attached directly to Discord signal embeds
- **Volume Profile (POC / Value Area)** — TPO-style approximation from OHLCV (see `market_structure.calc_volume_profile()` for why it's an approximation rather than tick-level "real" volume), rendered as a POC line + Value Area band (+ optional histogram, drawn from the left or the right edge of the chart — Settings → Volume Profile → Histogram side) on both the Discord PNG chart and the web dashboard's canvas chart overlay. On by default, configurable bin count/lookback/Value Area % from the web dashboard
- **Market Structure module (`market_structure.py`)** — single shared implementation of Volume Profile, support/resistance, and demand/supply zone detection, used identically by the Discord chart, the web chart, and the live signal path (`get_market_structure()`), so none of them can ever compute different levels for the same market. All structural calculations use only confirmed (closed) bars — the still-forming candle is explicitly excluded before any of them run
  - **Support/Resistance** — pivot-based, clustered by proximity (single-linkage: compared against the nearest already-accepted level in the cluster, not a fixed anchor, so a chain of close pivots merges into one level instead of splintering), each level carries a `touches` count as a significance measure
  - **Demand/Supply zones** — a tight consolidation ("base") immediately followed by a strong, high-volume displacement move out of it; each zone is scored (tightness of the base, size of the displacement, volume confirmation) and tracked as `fresh` / `tested` / `weakened` / `broken` as price revisits it later. Rendered as colored bands with a centered label on both the Discord PNG and the web chart (canvas overlay — `lightweight-charts` has no native primitive for arbitrary rectangles/text). **On by default**, fully configurable (ATR period, lookback, base/impulse bar counts, max zones kept, base tightness, minimum displacement, minimum volume ratio) or toggled off entirely from the web dashboard — informational only right now, not yet read by confidence scoring or TP capping, so disabling it also skips the extra per-bar work on the live scan, not just the chart overlay
  - **Market-structure overlay (BOS / CHoCH / FVG)** — optional, off by default, purely visual: break-of-structure and change-of-character lines and still-open fair value gaps drawn on the web chart and the Discord `!chart` picture (`smc.py`, closed candles only). Built after the `!smcsim` event study found no tradable edge in these events, so nothing here feeds signals, filters, TP/SL or confidence
- **Relative Strength module (`relative_strength.py`)** — trend of an asset's price ratio against BTC (the natural benchmark for everything else; BTC is self-excluded from comparing against itself), using a plain N-bar return + SMA on the ratio rather than another adaptive layer stacked on top of an already highly adaptive system. Reuses the asset's own already-fetched OHLCV, fetches only the BTC side, and aligns the two series by timestamp (not position) since they're fetched independently
- **TP obstacle cap** — the adaptive TP2 target is capped against the nearest *significant* S/R or Volume Profile level between entry and the raw target (an S/R level needs a minimum touch count to count; POC/VAH/VAL always count), but only if the cap still clears the minimum R:R — a weak or too-close level can never turn a good signal into a nonsensical target. Live-path only, deliberately not applied in the startup/manual backtest, so the adaptive TP training distribution isn't contaminated by its own capping policy. The raw (uncapped) target and the capping reason/level are both recorded alongside the executed trade
- **Confidence scoring (`calc_confidence()`)** — a 0–100 informational score attached to every signal (regime/ATR/FRAMA/signal-confluence/HTF-bias/on-chain components, plus small ±5 `relative_strength`/`volume_profile` nudges from the two modules above), logged into signal history for later analysis. **Does not gate entry** — nothing in the codebase currently thresholds on this score; it exists so a new component's real predictive value can be checked against actual outcomes instead of assumed
- **Raw-outcome tracking (`update_raw_outcome()`)** — continues measuring MFE/MAE for a closed trade for up to `MAX_HOLD_BARS` past its actual exit, independent of whatever TP/SL policy closed it. Exists because a trade's outcome is normally truncated the instant it closes, which makes any *change* to TP/SL policy partly self-referential (the "before" data already reflects the old policy) — raw MFE/MAE is a policy-free read of what the market actually did next, used to validate whether a policy change (or a new confidence component) is really an improvement
- **`!btprune` / web "Remove stale" (audit → prune)** — after the logic changes (e.g. v5.1.0's HTF bias fix) the stored backtest records can include signals the current logic no longer produces (`stale backtest` in `!btaudit`). `!btprune [fill|backfill|all] [yes]` (web: Backup tab → Remove N stale / Rebuild) removes exactly those: closed records of backtest origin that the last audit found stale, re-checked against the history as it is now. Live records and open trades are never removed; preview without `yes`; a `pre-prune` safety backup is taken first. With `fill`/`backfill`/`all` the missed/older signals are added in the same step (rebuild); a prune-only run keeps the audit valid for a later `!btfill`.
- **Local candle database (`candles.py`, `!candles`)** — Gate returns at most 10 000 candles back for any timeframe (~7 days of 1m, ~14 months of 1h), so older data is lost unless kept. A background collector stores every closed `1m`/`1h`/`4h`/`1d` bar of the scanned pairs in `data/candles.db`, recording gaps instead of faking bars. Simulators and backtests (`backtest_history`, `!compsim`, `!tp1sim`, `!filtersim`, `!autofilter`, `!smcsim`, optimizers…) now read their candles from this database and ask the exchange only for what happened since the newest stored bar, so a run needs one small request instead of dozens of pages; if the database cannot serve a request safely (other pair/timeframe, too little or holey history, error) they fetch everything from the exchange as before. The results are the same bars the exchange would give. The web chart, the Discord chart image and the TA tab use the same database + short exchange tail (a chart view costs one small request; the web chart now offers 1000 and 2000 bars), and the intrabar 1m TP/SL check reads its 1m backlog from the database in one go (no 1000-candle cap) and asks the exchange only for the newest candles. The live scanner still reads straight from the exchange. Simulations also fetch the higher-timeframe (HTF bias) bars for their whole window; before v5.1.0 that was one request capped at ~999 bars, so on long runs the older part of the window silently had a neutral HTF bias.
- **Web notifications (bell in the top bar)** — signals opening, TP1 hits, closed trades (new: the web used to get nothing for these), market shocks and on-chain anomalies are stored server-side (`notifications` table in `mufca.db`, newest 200 kept) and pushed live over the WebSocket. The dashboard shows an unread badge, a dropdown of the last 50 events (click → chart of that pair), a short toast and a `(n)` tab-title prefix. "Read" is remembered per device; the list is the same everywhere. `GET /api/notifications?limit=&after=`. Events are recorded even when Discord/system alerts are muted. Service events land there too: the AI verdict rejecting a signal, the candle collector failing 3 cycles in a row, new gaps in `candles.db` (at most hourly), and a failed history backup.
- **Historical experiment tooling (`!components`, `!compsim`, `!tp1sim`, matching web dashboard controls)** — rather than waiting weeks for enough live signals to evaluate an idea, these dry-run a backtest against real historical OHLCV and report the same win-rate/PnL breakdown, split by track and market regime:
  - **`!components` / `!compsim`** — does `relative_strength`/`volume_profile` actually correlate with trade outcome, or just add noise? `!components` reads live signal history as it accumulates; `!compsim` replays real historical data (reconstructing both components point-in-time at each simulated entry) instead of waiting
  - **`!tp1sim`** — compares breakeven / quarter / half (current default) / three-quarter SL-after-TP1 policies against real history, tracking (and separately reporting) trades that reached TP1 but timed out before resolving either way, since a looser post-TP1 SL needs more bars to resolve than a tighter one and is otherwise silently under-counted relative to it
  - **`!filtersim`** — filter ablation: the live filter setup vs. each entry filter switched off (or on, if it is currently off) one at a time, the "trend cluster" (FRAMA direction + FRAMA slope + CHOP + HTF — four answers to the same "is there a trend?" question) off together, and everything off, reporting trades / win rate / avg PnL ± standard error per variant, plus a funnel (how many raw A/U triggers each filter rejected, and how many *only* that filter rejected). Variants are passed to `backtest_history()` as local overrides (config is never touched). Spread is live order-book only and can't be backtested
  - **`!walkfwd`** (Settings → "Walk-forward check", `POST /api/walkfwd`) — rolling walk-forward check of the filter auto-tuner (`walk_forward.py`). `!autofilter` confirms its pick on ONE out-of-sample window; this cuts the history into `WALKFWD_FOLDS` (default 4) expanding-train / rolling-test folds after an initial `WALKFWD_INITIAL_TRAIN_FRACTION` (40%) of training-only data, applies the tuner's own rule (best of the 256 sets by net PnL, adopted only if it beats the current set beyond noise) to each training part and trades the chosen set on the next block it never saw. Summed over folds that is the out-of-sample value of re-tuning, reported against keeping the current set, everything on and everything off, together with how much of the in-sample gain survived and how stable the pick is fold to fold (distinct picks, per-filter share of folds where it was on). Verdict per pair/timeframe: robust (gain beyond noise, better in most switched folds, and re-tuning switched the set in at least `WALKFWD_MIN_SWITCHED_FOLDS` = 2 folds - one lucky block is not enough) / stable (re-tuning would never change anything) / not robust / inconclusive. Pinned sets are also audited: the pinned set vs the set it replaced (or the global toggles) on the bars entered AFTER it was pinned - data the pinning decision never saw - and on the newest `WALKFWD_RECENT_FRACTION` (20%) of bars. Dry run: nothing is applied or written. `!walkfwd [pair] [tf] [bars] [folds=N]` (default 6000 bars)
  - **`!smcsim`** (Insights → Simulate → "SMC event study", `POST /api/smcsim`) — Smart Money Concepts as a *research study*, not a signal: detects liquidity sweeps, BOS/CHoCH, fair value gaps and "sweep then structure shift" on every closed candle of real history (`smc.py`), enters at the next bar's open and compares 6/12/24-bar directional return and a ±1 ATR race against the any-bar baseline for the same direction. Fast (no backtest), parameters fixed on purpose, feeds no entry/filter/setting and writes nothing
  - **`!filterstats`** — the same funnel measured live (`filter_stats.py`, stored in `mufca.db`): counting only, never affects entries
  - **`!autofilter`** (Settings → "Auto-tune filters", `POST /api/autofilter`) — per pair AND timeframe: one backtest records every raw trigger with the filters that reject it, all 256 on/off sets of the 8 backtestable filters are replayed, and the set with the best net PnL (`AUTOTUNE_FEE_PCT` per trade) is pinned in `data/filter_overrides.json` (wins over the global toggles for live entries, backtests and chart lamps). Chosen on the oldest 60% of history; applied only if it beats the current set beyond noise and the newest 40% confirms it. `preview` reports without applying, `full` skips the out-of-sample check, `show` / `revert` / `clear` manage pinned sets (`GET /api/filter-overrides`, `POST /api/filter-overrides/revert`, `DELETE /api/filter-overrides`). The FRAMA slope check now has its own toggle (`slope`)
  - All of the above are dry-run: nothing is written to `signals_history.json`, and no live setting is changed as a side effect
- **Low-volume gate (`!volume`, `!volfit`, Settings → "Low-volume gate")** — blocks NEW entries while the signal bar's volume is far below normal for the pair/timeframe (weekends, holidays and dead hours are thin and easy to push around). "Thin" can be read four ways (`volume_gate.py`, all oriented "higher = more liquid", an entry is blocked below the threshold), computed from the OHLCV the bot already fetches, no calendar and no extra request: `bar` = quote volume of the signal bar ÷ median quote volume of the prior `baseline_days` (default 14) on the same timeframe; `smooth` = mean of the last 3 bars ÷ the same median; `thin` = normal price move per unit of volume ÷ this bar's (a big move on little volume is the manipulation fingerprint); `how` = the bar ÷ the median of the same hour of the week over the previous 8 weeks (a normally quiet weekend slot is compared with other weekend slots; needs 3+ weeks of live history, so it is unavailable on small timeframes such as 15m). A bar with no measurable baseline passes. Off by default; state in `data/volume_filter.json` (`metric`, `threshold`, `baseline_days` and per pair/timeframe `overrides` of `{metric, threshold}`; old files with a bare number are read as the `bar` metric). A blocked signal opens nothing and is stored as a shadow record (`blocked_by="low_volume"`, with `vol_metric` / `vol_ratio`). `!volfit` / `POST /api/volfit` picks the metric AND threshold per pair and timeframe from history: every raw trigger is recorded with all four readings, thresholds 0.30-0.90 are replayed per metric on top of the pair's current filter set and scored by net PnL, chosen on the older 60% and kept only if it beats noise (the bar rises with every extra metric compared, to pay for the multiple comparisons), blocks enough trades, sits on a plateau and - for the single best metric only - is confirmed on the newest 40%; otherwise the gate stays off for that pair/timeframe. The report also compares weekend and weekday trades. `!volume [metric <m>]`, `GET /api/volume-gate[/live]` (live values of all four metrics), `POST /api/config/volume-gate`; the backtest itself ignores the gate (like the Entry switches)
- **Entry switches + shadow tracking** — Settings → *Entry: A/U-track long/short* turns one track+side off (in TREND only, or in every regime) without a redeploy; open trades are untouched. A blocked signal is not forgotten: it is run through the normal SL/TP/R:R pipeline as a dry run and stored in `mufca.db` (document `shadow_signals`) (never in `signals_history.json`, so it can't train adaptive TP/SL or skew hit-rate stats), then its outcome is replayed from the bars that follow (closed-bar model like the backtest, one position per track + `COOLDOWN_BARS`). `!components shadow` / the Components tab's *Include shadow* box report those outcomes as separate rows, never pooled with real trades — so a switched-off combination can still be re-checked on live data. A **SHDW** lamp in the web top bar shows it at a glance: amber = an Entry switch is active (glows with the number of open shadow positions, flashes when a new one is recorded), dim = switches off again but records kept, hidden = nothing to show; hover for per-track counts and the last record time, click to jump to Insights The backtests (`!compsim`/`!tp1sim`) ignore the switches Each switch can also be overridden per pair and timeframe (Settings → "Entry switches per pair / timeframe", or `!entry <pair> <tf> <key> <allow|trend|all|inherit>`); an override wins over the global mode there, no override = the global mode applies.
- **Web dashboard** — FastAPI + React, served from the same container on port `8585`. Status, Chart, History, and Insights tabs (all live-updated over WebSocket) — Insights groups on-chain/derivatives bias, order book spread, confidence-component analysis, and the historical-experiment tools (`!tp1sim`/`!compsim` equivalents) under one tab with a sub-nav — plus a Settings panel to edit market mode, HTF bias, CHOP thresholds, adaptive TP, SL-after-TP1 mode, Discord notification toggle, scan/on-chain refresh intervals, all indicator parameters (FRAMA/MFI/Andean/UT Bot), Volume Profile, demand/supply zones, and chart colors — no redeploy needed
- **Signal & filter lamps** — top-bar indicator showing live MFI/Andean/UT Bot signal state plus every filter's pass/block direction (including an R:R lamp), computed with the exact same functions the scanner itself uses, so the lamps never disagree with what actually opens a trade
- **NYSE lamp** — top-bar indicator (`GET /api/nyse`, `app/market_hours.py`) for the New York trading day: blue = pre-market (04:00-09:30 ET), green = regular session, yellow = after-hours (to 20:00 ET), dim = closed. Uses the `pandas_market_calendars` NYSE calendar, so exchange holidays, early closes (13:00 ET session / 17:00 ET after-hours) and US daylight saving are handled automatically; the tooltip shows when the state changes next, in your local time and in ET. Informational only — nothing in the signal logic reads it
- **TA tab (daily trend lines + forming pattern)** — `trendlines.py`, `GET /api/ta`, web dashboard → TA. On the daily candles of each tracked pair it draws an automatic resistance and support line and names the pattern they form (ascending / descending / symmetrical triangle, rising / falling wedge, rising / falling channel, range, bull / bear flag), with the touch points, a dashed projection to the apex, the apex distance, the price position between the lines and a breakout status. Lines are fitted in log-price space through confirmed fractal pivots and need `TA_MIN_TOUCHES` (3) touches, no earlier close beyond them, alternating touches on the two lines and a minimum length; only **closed** daily bars are used, so a line moves only when a new daily bar closes or a new pivot is confirmed. **Informational only** — nothing in the signal path, filters or confidence score reads it, and it has not been measured against trade outcomes (on pure random walks the detector still reports a pattern in roughly one case in five). Thresholds are `TA_*` constants (defaults in `trendlines.DEFAULTS`). The same tab also draws **EMA 50 / EMA 200** of the daily closes (a Moving averages card shows price vs each EMA, whether EMA 50 is above or below EMA 200 and the latest golden/death cross) and marks three **candle patterns** on closed daily bars with fixed geometric rules (`trendlines.CANDLE`): *Pin Bar* (range ≥ 0.8 ATR, body ≤ 30% of the range, one wick ≥ 60% and the other ≤ 20%), *Engulfing* (opposite colours, the body covers the whole previous body, previous body ≥ 0.25 ATR) and *Inside Bar* (high and low strictly inside the previous bar, whose range ≥ 0.8 ATR). Bullish / bearish describes the candle shape, not a forecast; A **Nadaraya-Watson Envelope** layer (off by default; defaults h=8, ×3, 500-bar window, raw closes, as the LuxAlgo TradingView indicator; bandwidth, multiplier, window, band line style (dashed by default), the middle-line switch and the three line colours — upper green, lower red, middle grey — are in Settings → NW Envelope, saved in `data/nwe.json` and `chart_colors.json`, `POST /api/config/nwe`) is available in two modes switched by *Smoothing*: **on** = the indicator's repainting-smoothing mode (kernel looks both ways inside the window, constant band half-width = 3 × MAE, the newest bars are redrawn when a daily bar closes, exactly like on TradingView) and **off** = a causal version that uses only past bars (rolling 499-bar MAE) and never changes once drawn. The Moving averages card shows where the last close sits against the bands. All layers can be switched on and off in the tab (remembered per browser)
- **Android push notifications** — Firebase Cloud Messaging, device registration/dedup via the web dashboard's Settings panel or the Android app, test-push endpoint to verify the full server → Firebase → device pipeline
- **R:R and bar-low/high guard** — skips signals with R:R < 1.5 (configurable via `MIN_RR`) or SL already hit by bar
- **Trade tracking** — TP1/TP2/SL hit detection, MAE/MFE recording (saved immediately on every change, not throttled), force-close after N bars
- **Startup backtest** — auto-populates signal history from 3000 bars, using the same adaptive TP logic as live signals (`calculate_combined_tp`) so backtest and live are trained on the same distribution
- **Thread-safe file I/O** — atomic writes via `.tmp` files, per-ticker/timeframe async locks
- **Retry fetch** — exponential backoff on Gate.io rate limits
- **Graceful shutdown** — on `SIGTERM`/`SIGINT` the bot flushes all in-memory signal history and active-position state to disk and closes the Discord connection cleanly before exiting
- **Full data persistence** — all settings and history survive container restarts
- **Multi-module architecture** — `config`, `indicators`, `volume_indicators`, `market_structure`, `relative_strength`, `signals`, `state`, `onchain`, `derivatives`, `spread`, `push`, `bot`, `discord_commands`, `chart`, `chart_data`, `web_api`, `embeds`, `utils`

---

## AI verdict (Gemini second opinion)

Optional and **informational only** — it never blocks or changes a signal. After a signal has been opened and its Discord / web / push notifications are out, a background task sends Gemini a compact snapshot (closed-bar digest of the signal timeframe: changes, ATR, EMAs, RSI, relative volume, 50-bar range, last 12 candles) plus the trade's own levels, regime, funding/OI, and gets back `approve` / `neutral` / `reject`, a confidence, a `news_risk` (low/medium/high) and a short reason. The bot's own confidence score is deliberately not sent, so the opinion stays independent.

- Where it shows: an extra field on the Discord signal embed (added a few seconds after the signal), a dot in the web History tab, the web **AI** tab, `!aistats`.
- If the key is missing, the request times out or Gemini errors, the signal simply has no verdict (a failed attempt is stored as `n/a` so it is not retried or miscounted).
- The point of the first phase is measurement: `!aistats` / the AI tab compare win rate and PnL of approve vs reject vs no-verdict trades. Only trade on it, if ever, once those groups are large enough to show a real gap.
- Setup: put `GEMINI_API_KEY` (aistudio.google.com) in `.env` and restart the container. Model, timeout and Google Search grounding (news; Google bills grounded requests per search query after a monthly free allowance) are changed live in the AI tab or with `!ai`.

---

## Stack

**Backend**
- Python 3.11
- `discord.py` — bot framework
- `ccxt` — Gate.io API (spot & futures)
- `pandas`, `numpy` — indicator calculations
- `numba` — JIT-compiled rolling Hurst exponent (~500x faster than the pandas/apply equivalent); falls back to pure Python automatically if unavailable
- `matplotlib`, `mplfinance` — candlestick chart rendering (Discord `!chart`)
- `aiohttp` — async Etherscan/CoinGecko requests for the on-chain module
- `firebase-admin` — Android push notifications (Firebase Cloud Messaging)
- `FastAPI` + `uvicorn` — web API, runs in the same asyncio event loop as the Discord bot

**Frontend (`web/`)**
- React 18 + Vite
- `lightweight-charts` — candlestick/indicator chart, WebSocket-driven live updates

**Infra**
- Docker (multi-stage: Node build → Python runtime, single image/container) + GitHub Actions CI/CD

---

## Project Structure

```
mufca-bot/
├── app/
│   ├── main.py               # Entry point — runs Discord bot + web API together, graceful shutdown
│   ├── config.py             # Settings, file I/O helpers, thread locks
│   ├── indicators.py         # ATR, CHOP, FRAMA, MFI, Andean, UT Bot, Heikin Ashi, K-Means
│   ├── volume_indicators.py  # OBV-based volume flow score (confidence & leverage)
│   ├── market_structure.py   # Volume Profile, support/resistance, demand/supply zones — single shared implementation for Discord chart, web chart, and the live signal path
│   ├── relative_strength.py  # Asset-vs-BTC ratio trend (relative strength confidence component)
│   ├── signals.py            # Signal logic, filters, backtest, HTF bias, adaptive TP/SL, TP-obstacle cap, historical-experiment runners (run_tp1_mode_comparison, run_component_backtest)
│   ├── state.py              # Signal history, MFE/MAE tracking, raw-outcome tracking, TP1/TP2 adaptive TP, confidence-component analysis
│   ├── onchain.py            # Etherscan + CoinGecko on-chain bias
│   ├── derivatives.py         # Gate.io funding rate + open interest bias (futures only)
│   ├── spread.py              # Order book spread collection + live liquidity gate (spot & futures)
│   ├── testnet_trader.py      # Gate.io testnet mirror of the bot's trades (header switch, !testnet) — demo money only
│   ├── scalpsim.py            # 5m/15m scalping check after costs (!scalpsim, /api/scalpsim) — measurement only
│   ├── confsim.py             # entry confirmation on the live bar: wait 1m/5m/15m, skip-if-drifted rules (!confsim, /api/confsim) — measurement only
│   ├── walk_forward.py        # Rolling walk-forward check of the filter tuner + audit of pinned filter sets (!walkfwd, /api/walkfwd)
│   ├── smc.py                 # Smart Money Concepts: the !smcsim event study (sweeps, BOS/CHoCH, FVG vs. any-bar baseline) and the chart overlay of BOS/CHoCH lines and open FVGs; research / visual only
│   ├── ai_filter.py           # Gemini "second opinion" on each new signal (informational only): market snapshot, request, verdict parsing, !aistats statistics
│   ├── candles.py             # local candle database (candles.db): keeps every closed 1m/5m/15m/1h/4h/1d bar Gate serves, records gaps
│   ├── storage.py             # SQLite storage (mufca.db): signal history + position snapshot, parameterized SQL only, one-time import from the old JSON files
│   ├── shadow.py              # Shadow tracking of entries an Entry switch blocked (outcome replay, kept out of signals_history)
│   ├── market_hours.py        # NYSE session state (pre / open / after-hours / closed, holidays, early closes) for the top-bar NYSE lamp
│   ├── filter_stats.py        # Live entry-filter funnel counters (which filter rejected how many raw triggers)
│   ├── sim_jobs.py            # Background jobs for !tp1sim/!compsim/!filtersim/!smcsim/!walkfwd and /api/tp1sim, /api/compsim, /api/filtersim, /api/smcsim, /api/walkfwd (one at a time, progress, cancel)
│   ├── sim_pool.py            # Process pool that runs those backtests on all CPU cores (SIM_WORKERS)
│   ├── sim_worker.py          # Worker process entry point used by sim_pool.py
│   ├── push.py               # Android push notifications (Firebase Cloud Messaging)
│   ├── chart.py              # Candlestick chart (PNG) generation for Discord `!chart`
│   ├── chart_data.py         # Same indicator data as chart.py, as JSON for the web dashboard
│   ├── trendlines.py         # Daily trend lines + forming pattern for the web TA tab (informational only)
│   ├── web_api.py            # FastAPI app — status/chart/config/devices endpoints + WebSocket live feed
│   ├── embeds.py             # Discord embed builders for signals
│   ├── discord_commands.py   # All Discord command handlers
│   ├── bot.py                # Bot setup, scanner loop, command registration
│   └── utils.py              # safe_fetch_ohlcv, parse_ohlcv, format_price, round_price, Timer cache
├── web/                       # React + Vite dashboard, built into app/static/ at image build time
│   ├── src/
│   │   ├── App.jsx
│   │   ├── api.js             # REST + WebSocket client
│   │   └── components/        # StatusPanel, ChartPanel, TaPanel, HistoryPanel, InsightsPanel
│   │                           # (Bias/Spread/Components/Simulate sub-views),
│   │                           # SettingsPanel, SignalLamps, NyseLamp, LoginScreen
│   └── package.json
├── requirements.txt
├── Dockerfile                 # multi-stage: builds web/ with Node, copies dist/ into the Python image
├── docker-compose.yml
└── .env.example
```

---

## Setup

### 1. Clone & configure

```bash
git clone https://github.com/AtomRz/mufca-bot
cd mufca-bot
cp .env.example .env
```

Edit `.env`:

```env
# Optional — Discord is not required to run the bot (see "Running without
# Discord" below). Leave DISCORD_TOKEN empty to disable it entirely, or set
# DISCORD_ENABLED=false to keep the token configured but temporarily disabled.
DISCORD_TOKEN=your_discord_bot_token
DISCORD_ENABLED=true
CHANNEL_NAME=general

# Optional — enables the on-chain bias module (confidence/TP/SL/leverage adjustments).
# If either key is missing, on-chain analysis is automatically disabled.
ETHERSCAN_API_KEY=
COINGECKO_API_KEY=

# Optional — Android push notifications (Firebase Cloud Messaging).
# Place the service account JSON at the path below (not committed to the repo).
FIREBASE_CREDENTIALS_PATH=/app/data/firebase-credentials.json
```

### 2. Run with Docker

```bash
docker compose up -d
```

The web dashboard is served on **`http://<host>:8585`** by the same container (built into the image from `web/` — no separate frontend container needed).

> **Hardening (optional env vars, see `.env.example`):** `WEB_TRUST_PROXY_HEADERS=1` makes the login lockout use `CF-Connecting-IP`/`X-Forwarded-For` — set it only when all traffic goes through a reverse proxy or Cloudflare Tunnel and port 8585 is not reachable directly (otherwise those headers are forgeable). `WEB_ENABLE_DOCS=1` re-enables `/docs` and `/openapi.json`, which are off by default.

### 3. Run locally

```bash
pip install -r requirements.txt
python main.py
```

### Running without Discord

Discord is entirely optional. The scanner, adaptive TP/SL engine, web dashboard,
WebSocket live feed, and Android push notifications all work identically with
or without it — only the Discord channel messages and `!commands` depend on it.

To run without Discord:
- leave `DISCORD_TOKEN` empty in `.env`, **or**
- keep the token set but add `DISCORD_ENABLED=false`

Either way, no gateway connection is attempted at startup — the container goes
straight to the scanner + web dashboard. This is a startup-time setting: edit
`.env` and restart the container to apply it (it isn't a live web toggle,
since establishing/tearing down the Discord gateway connection isn't something
that can be safely flipped at runtime without a restart).

If Discord *is* enabled, there's a separate, independent toggle in the web
dashboard's Settings panel — **"Discord signal notifications"** — that mutes
just the signal/TP1 channel messages while keeping the gateway connected (so
`!status` and other commands keep working). That one *is* a live toggle, no
restart needed.

---

## Persistent Data

All files are stored in `/app/data/` — mount this path as a host volume to persist across restarts.

| File | Purpose |
|---|---|
| `mufca.db` | SQLite database. Holds the signal history (MFE/MAE data for adaptive TP/SL), the active position snapshot, and the runtime-state documents that used to be separate JSON files: `shadow_signals`, `spread_history`, `filter_stats`, `derivatives_oi_baseline`, `onchain_baseline`, `onchain_baseline_ts`, `onchain_anomaly`, `onchain_bias_cache`, `closure_notified`, `devices`. Each old JSON file is imported automatically the first time its data is needed and kept as `*.migrated` (your rollback); the settings files below stay plain JSON |
| `candles.db` | Separate SQLite database of closed candles (futures/spot, ticker, timeframe, open time) for every scanned pair on `1m`, `5m`, `15m`, `1h`, `4h`, `1d`. Gate serves only the last 10 000 candles per timeframe (~7 days of 1m), so the bot keeps its own growing copy: a collector tops it up every 10 minutes (`CANDLES_CYCLE_SECONDS`), never stores a still-forming bar, and records any missing range in a `gaps` table instead of inventing data. Kept out of the history backups. `!candles` shows what is stored. Disable with `CANDLES_ENABLED = False` |
| `mode.json` | Spot / Futures mode |
| `htf_bias.json` | Active HTF timeframe |
| `ut_ha.json` | UT Bot Heikin Ashi toggle |
| `pairs.json` | Scanned pairs list |
| `chop_threshold.json` | Per-timeframe CHOP thresholds |
| `filter_toggles.json` | Per-filter on/off state — FRAMA, CHOP, ATR, HTF, fake breakout, liquidity sweep, Hurst, order book spread (editable from the web dashboard) |
| `tp_config.json` | TP mode, percentiles, history limit, auto-adjust state |
| `tp1_sl_mode.json` | SL-after-TP1 mode: breakeven / quarter / half (default) / three-quarter of the way to TP1 (editable from the web dashboard) |
| `discord_notifications.json` | Discord channel notifications on/off (editable from the web dashboard; independent of `DISCORD_ENABLED` — see "Running without Discord" above) |
| `system_alerts.json` | Market shock / abnormal on-chain alerts to Discord + push on/off (editable from the web Settings tab; off = web Status banner only) |
| `shock_guard_block_entries.json` | Market Shock Guard: block new entries during a shock on/off (editable from the web Settings tab; off = warn only) |
| `scan_interval.json` | Scanner poll interval — 15/30/60/180s (editable from the web dashboard) |
| `onchain_interval.json` | On-chain data refresh interval — 15m/30m/1h (editable from the web dashboard) |
| `derivatives.json` | Derivatives module on/off (funding rate + open interest bias, editable from the web dashboard) |
| `derivatives_interval.json` | Derivatives data refresh interval — 15m/30m/1h (editable from the web dashboard) |
| `volume_profile.json` | Volume Profile on/off, bin count, lookback bars, Value Area %, histogram visibility and side (editable from the web dashboard) |
| `zones.json` | Demand/supply zone detector on/off + all 8 detection parameters (ATR period, lookback, base/impulse bars, max zones, base tightness, min displacement, min volume ratio — editable from the web dashboard). Disabling also skips the detector's per-bar work on the live scan path, not just the chart overlay |
| `smc_overlay.json` | Market-structure chart overlay: on/off (default off), BOS/CHoCH lines on/off, open FVGs on/off, swing length, lookback, max lines, max gaps — editable from the web Settings tab without a restart; visual only |
| `ai_filter.json` | AI verdict settings: on/off, Gemini model, request timeout, Google Search grounding (editable from the web AI tab or `!ai`; the API key itself is only read from `GEMINI_API_KEY` in `.env`) |
| `indicator_config.json` | FRAMA/MFI/Andean/UT Bot parameters (editable from the web dashboard) |
| `chart_colors.json` | Chart color scheme (editable from the web dashboard) |
| `onchain_wallets.json` | Exchange wallets added/removed from the web UI (Insights → Verify wallets), merged on top of the defaults in `onchain.py` — survives restarts and code updates |

Stored as documents in `mufca.db` (no longer separate files):

- `derivatives_oi_baseline` — Previous-cycle open interest per ticker, used to compute the OI delta; written on a throttled interval (not on every fetch) and flushed immediately on graceful shutdown
- `spread_history` — Rolling per-pair order book spread samples (up to `SPREAD_HISTORY_MAX_SAMPLES`), used for the spread filter's own-history anomaly check; written on a throttled interval and flushed immediately on graceful shutdown — collected regardless of whether the filter is switched on
- `filter_stats` — Live entry-filter funnel counters per pair/timeframe/track/side (raw triggers, passed, rejected-by, rejected-only-by); written on a throttled interval and flushed on graceful shutdown; `!filterstats reset` starts over
- `closure_notified` — Trade-closure notification dedup set, capped at the last 2000 entries
- `devices` — Registered Android devices (FCM tokens) for push notifications
- `onchain_baseline` — Previous-cycle exchange ETH balances + timestamp, used to compute inflow/outflow delta — survives restarts so a restart doesn't delay flow analysis by a full cycle
- `shadow_signals` — blocked-entry shadow records (kept out of the signal history)
- `onchain_anomaly` — exchange-wallet anomaly state, kept across restarts
- `onchain_bias_cache` — last on-chain bias + fetch time, so a restart doesn't blank the dashboard

Note: on-chain data other than the baseline balances above (Fear & Greed, BTC dominance, etc.) is cached in-memory only (TTL = the configured on-chain interval) and is not persisted to disk — it rebuilds automatically after a restart.

**Docker Compose volume example:**
```yaml
volumes:
  - /mnt/apps/mufca-data:/app/data
```

---

## Discord Commands

> Everything in this section requires Discord to be enabled (`DISCORD_TOKEN` set and
> `DISCORD_ENABLED` not `false`) — see "Running without Discord" above. Without it,
> use the web dashboard instead; it covers the same functionality.

### 📊 Status & Info

| Command | Description |
|---|---|
| `!status` | Scanner status — all pairs, active trades, TP mode |
| `!pairs` | List currently scanned pairs |
| `!debug` | Debug info — scan count, history size, active trades, volume overview |

### 🔍 Scanning

| Command | Description |
|---|---|
| `!scan [TICKER] [TF]` | Manual scan. Example: `!scan ETH/USDT 4h` |
| `!add SOL/USDT` | Add pair to scanner (auto-runs backtest) |
| `!remove SOL/USDT` | Remove pair from scanner (also clears its derivatives cache/OI baseline and spread history) |
| `!delsignals SOL/USDT [TF] [yes]` | Delete accumulated signal history for a pair (optionally one timeframe only). Preview first, then confirm with `yes` |

### ⚙️ Configuration

| Command | Description |
|---|---|
| `!mode spot` \| `!mode futures` | Switch Gate.io market type |
| `!htf 1d` | Change the global HTF bias timeframe (`2h`, `4h`, `6h`, `12h`, `1d`, `3d`, `1w`). `!htf 1h 4h` gives one trading timeframe its own HTF, `!htf 1h default` removes it |
| `!utha on` \| `!utha off` | Enable/disable Heikin Ashi for UT Bot |
| `!chop` | Show CHOP thresholds per timeframe |
| `!chop 1h 55` | Set CHOP threshold for 1h (default: 55) |
| `!chop 4h 61.8` | Set CHOP threshold for 4h (default: 61.8) |

### 🎯 Adaptive TP

| Command | Description |
|---|---|
| `!tpconfig` | Show full TP configuration |
| `!tpconfig mode safe` | Switch to safe mode (50th %ile — higher win rate) |
| `!tpconfig mode aggressive` | Switch to aggressive mode (75th %ile — higher profit) |
| `!tpconfig limit 30` | Set signal history limit (default: 25) |
| `!tpconfig percentile 70` | Change aggressive percentile |
| `!tpconfig safe 50` | Change safe percentile |
| `!tp long ETH/USDT 4h` | Preview adaptive TP1/TP2/SL without firing a signal |

### 📈 Charts, On-Chain & Derivatives

| Command | Description |
|---|---|
| `!chart [PAIR] [TF] [LIMIT]` | Candlestick PNG with FRAMA, BB, S/R, volume & MFI panels. Example: `!chart ETH 4h 100` |
| `!onchain` | Show current on-chain bias (exchange flows, Fear & Greed, BTC dominance) |
| `!ethtrace [EXCHANGE] [MIN_ETH]` | Find an exchange's new wallets after a rotation: lists big counterparties (≥ MIN_ETH, default 1000) of its tracked wallets that the bot doesn't track yet. Read-only. Example: `!ethtrace Binance 500` |
| `!ethverify [EXCHANGE] [MIN_ETH]` | Health check of an exchange's tracked wallets (active / conduit / holding / stale) plus add / review / skip verdicts for new counterparties. Read-only; wallets are added/removed with the buttons in the web UI (Insights → Verify wallets). Example: `!ethverify Binance` |
| `!derivatives [PAIR]` | Show current derivatives bias — funding rate + open interest (futures mode only). Example: `!derivatives ETH/USDT` |
| `!spread [PAIR]` | Show current order book spread + filter status/warm-up progress, works even while the filter is off. Example: `!spread ETH/USDT` |
| `!spread [PAIR] reset [yes]` | Reset one pair's spread warm-up history (preview first, confirm with `yes`); the web UI has the same "Reset history" button (Insights → Spread) |
| `!aistats [live\|backtest\|all]` | Win rate / PnL of closed trades grouped by the Gemini verdict (approve / neutral / reject / none) and by news risk — does the second opinion predict anything? |
| `!ai [test \| on\|off \| grounding on\|off \| model CODE \| timeout SECONDS]` | Show / change the Gemini second-opinion settings live; `test` sends one tiny request to check the key, the model and the reply format (informational only, never blocks a signal) |
| `!reset_cache` | Clear the HTF bias, on-chain, and derivatives data caches and force a fresh fetch (deliberately does not touch spread history — see `!spread reset`) |

### 📚 History & Stats

| Command | Description |
|---|---|
| `!signals` | Signal history summary for all pairs |
| `!signals ETH/USDT` | Signal history for a specific pair |
| `!signals ETH/USDT 4h long` | Detailed history for pair/TF/side |
| `!history` | Live trade history for all pairs (in-memory, resets on restart) |
| `!history ETH/USDT 4h` | Trade history for specific pair/TF |
| `!components [min_n] [split] [shadow]` | Does the `relative_strength`/`volume_profile` confidence component actually correlate with outcome, on live signal history so far? (default `min_n=30`). `split` also buckets by track and regime; `shadow` adds separate rows for entries an Entry switch blocked (see below) |

### 🧬 Historical Experiments

Dry-run — replay real historical OHLCV instead of waiting on live signals to accumulate. Nothing is written to `signals_history.json`, no live setting is changed.

| Command | Description |
|---|---|
| `!compsim [pair] [tf] [bars] [min_n]` | `!components`, sourced from a backtest instead of live history — reconstructs `relative_strength`/`volume_profile` point-in-time at each simulated entry |
| `!tp1sim [pair] [tf] [bars]` | Compares breakeven/quarter/half/three-quarter SL-after-TP1 on real historical data, split by track/regime, with timed-out (reached TP1, never resolved within `MAX_HOLD_BARS`) trades tracked separately so a looser SL isn't silently under-counted relative to a tighter one |
| `!filtersim [pair] [tf] [bars]` | Filter ablation on real historical data (dry-run): live setup vs each filter flipped one at a time, trend cluster off, all off; plus a baseline funnel |
| `!smcsim [pair] [tf] [bars]` | SMC event study on real history (research only, default 6000 bars): sweeps, BOS/CHoCH, FVG, sweep→shift; Δ vs. the any-bar baseline and ±1 ATR race win rate at 6/12/24 bars |
| `!scalpsim [pair] [tf] [bars] [fee=0.10] [slip=0.01] [family=revert\|trend\|sweep\|session\|all] [maker]` | Scalping check on 5m/15m (also Lab → "Scalping check", `POST /api/scalpsim`, `scalpsim.py`), net of fee + slippage, older 60% vs newest 40%; ✅ only if positive in both windows with enough trades, plus what holds on every pair. Entry at the next bar's open, one position at a time, stop wins a bar that holds both levels, time stop after 30 bars. Families: **revert** (default; fades in a flat market with the target at the mean — VWAP ±2σ band, range-extreme sweep, RSI(5) beyond the Bollinger 2.5σ band — × three ATR stops), **trend** (VWAP/EMA20 pullback, range break — did not hold on ETH/BTC 5m/15m, v5.19.0; the fades did not hold either, v5.20.0), **sweep** (v5.22.0: take-out of the 30-bar high/low with a reclaim, or followed by a fair-value gap; stop behind the swept extreme, target 1.5/2/2.5 ATR), **session** (v5.22.0: opening-range breakout after the NYSE open — first 15 min, DST and holidays respected, one trade a day, stop at the other side of the range, target 1R/1.5R/2R). `maker` = best case for limit orders: 0.03% round-trip fee, no slippage — assumes every limit order fills at the exact price, so it is an upper bound, not a forecast. Order-book / tape, open-interest and macro-event ideas are not testable (no such history is stored). Measurement only — no live signal is produced and nothing is applied. Prints the cost-to-ATR ratio first, because on 5m the fee is often most of a typical bar |
| `!confsim [pair] [tf] [bars] [delay=1m,5m,15m]` | Would waiting for the live bar before entering beat entering at the signal close? Replays the taken trades on the stored 1m/5m/15m candles under skip-if-drifted / enter-only-if-in-favour rules, pooled over pairs, with a bootstrap interval and an early/late split (also Lab → "Entry confirmation"). Measurement only; re-run every few weeks as candles accumulate |
| `!schedule [days <mon,tue,...\|all>\|holidays <on\|off>]` | Signal scan schedule: UTC weekdays (and, optionally, NYSE holidays) on which the bot looks for NEW signals. Off = no new signal opens and no shadow record is captured; open trades are still managed (also Settings → Scan schedule). Default: every day, holidays scanned |
| `!testnet [on\|off\|pair <ETH\|BTC> <USDT, 0 = off>\|days <mon,tue,...\|all>\|holidays <on\|off>\|test\|status]` | Gate.io **TESTNET** (demo money) mirror of the A-/U-track trades (also the header switch and the web Testnet tab with the margin of each pair, `/api/testnet`, `testnet_trader.py`). While ON, every trade the bot opens is repeated on the testnet account: market entry with `margin × recommended leverage`, an exchange-side stop, half of the contracts at TP1, the rest at TP2, the stop is re-placed at the `TP1_SL_MODE` level after TP1 fills; the mirror closes when the model closes. OFF stops new testnet trades only (open ones are still managed). The margin per trade is set per pair on the Testnet tab (`!testnet pair ETH 500`); 0 = that pair is not traded, there is no common margin (a pair added later starts at 0). The Testnet tab and `!testnet status` also check on the exchange that every open mirror really has its stop. One testnet position per ticker; stale or too-small signals are recorded as skipped. The client is sandbox-only and refuses to run if any endpoint is not a testnet one. Needs `GATE_TESTNET_KEY` / `GATE_TESTNET_SECRET` in `.env` (perpetual futures read+write key from testnet.gate.com, no withdrawals). Testnet fills are not real-market fills. Schedule: weekday ticks (UTC day of the signal) and a skip-NYSE-holidays switch gate NEW trades only; a blocked signal is recorded as skipped |
| `!filterstats [pair] [tf]` / `!filterstats reset` | Live filter funnel: raw triggers, how many passed, which filters rejected the rest (counting only) |

Both run as a **background job on all CPU cores** (see `SIM_WORKERS` in `.env.example`) and only one simulation runs at a time — a second request is refused until the first finishes. The bot posts a progress line about every 90 s. Worker processes run at lower priority, so the live scanner is not starved.

### 🧪 Testing

| Command | Description |
|---|---|
| `!forcerun long ETH/USDT 4h` | Force-fire signal bypassing all filters (always opens on the A-track, by design — see `discord_commands.py`) |
| `!reset yes` | Clear all signal history and re-run backtest |

---

## Web Dashboard

FastAPI + React, served from the same container as the bot on port **`8585`** — no separate deployment, no duplicate exchange fetches (the dashboard reads the same `bot.state` and `config` the scanner already computed each scan cycle).

**Tabs:**
- **Status** — scanner stats, active A-track/U-track trades per pair/timeframe, live-updated over WebSocket
- **Chart** — candlestick chart (FRAMA channel, Bollinger Bands, support/resistance, demand/supply zones with state labels, Volume Profile, volume, MFI with K-means overbought/oversold bands), per pair/timeframe/track, auto-refreshes on each scan tick and new signal
- **History** — win-rate/PnL/MFE/MAE summary per pair/timeframe/side/track, plus a grand-total row and a drill-down into individual closed trades
- **Insights** — sub-nav across four views:
  - **Bias** — on-chain bias snapshot (ETH exchange flow, Fear & Greed, BTC dominance) and derivatives bias (funding rate, open interest), plus the resulting TP/SL/leverage multipliers
  - **Spread** — live order book spread + filter status/warm-up progress
  - **Components** — `!components`' report, in-browser
  - **Simulate** — `!tp1sim`/`!compsim`, in-browser: pick a pair/timeframe/bar count, run, see the result as a table instead of Discord text. Runs as a background job with a progress bar and a Cancel button; the result is kept for a few hours, so it survives a reload or a tab switch (`POST /api/tp1sim` / `/api/compsim` return `202` + a job id, poll `GET /api/sim-jobs/{id}`; `DELETE` cancels)
- **AI** — settings of the Gemini second opinion (on/off, model, timeout, Google Search grounding) and the check that matters: win rate / PnL of closed trades grouped by verdict (approve / neutral / reject / no verdict) and by news risk. The verdict is also shown as a dot in the History tab's trade list (hover for the reason)
- **Settings** — everything below is editable at runtime, no redeploy or restart required:
  - Market mode (spot/futures), HTF bias, UT Bot Heikin Ashi toggle
  - SL-after-TP1 mode (breakeven / quarter / half / three-quarter of the way to TP1)
  - Discord signal notifications on/off
  - Scanner poll interval (15/30/60/180s), on-chain refresh interval (15m/30m/1h), and derivatives refresh interval (15m/30m/1h)
  - Derivatives module on/off (futures only — funding rate + open interest bias)
  - Signal filter toggles (FRAMA, CHOP, ATR, HTF, fake breakout, liquidity sweep, Hurst regime filter, order book spread filter — Hurst and spread off by default)
  - Per-timeframe CHOP threshold
  - Adaptive TP mode/percentiles/history limit
  - Tracked pairs (add/remove, with an option to also purge accumulated signal history)
  - All indicator parameters — FRAMA length/multiplier, MFI length/K-means training size, Andean length/signal smoothing/confirmation window, UT Bot sensitivity/ATR period, Bollinger Bands length/StdDev, S/R pivot window/max levels shown
  - Chart colors (FRAMA, Bollinger, support, resistance, MFI line, MFI overbought/oversold, candle up/down, TP/SL lines, long/short signal markers)
  - Volume Profile — on/off, bin count, lookback bars, Value Area %, histogram visibility, histogram side (left / right)
  - Demand/Supply zones — on/off (also gates the live-path computation, not just the chart), ATR period, lookback, base/impulse bar counts, max zones kept, base tightness, minimum displacement, minimum volume ratio
  - Market structure (BOS / CHoCH / FVG) — on/off, which parts to draw, swing length, lookback, max break lines and open gaps; visual only, applies to the web and Discord charts on the next refresh
  - Android push — registered device count/names, send a test push

Changing market mode, HTF bias, or any indicator parameter resets active position tracking state — same behavior as the equivalent Discord commands, since these changes affect what "warmed up" and "in-progress signal" mean for the scanner.

**Top bar:** live connection status, market mode, HTF bias, CHOP/trend/suggested-leverage pulse for the pair selected on the Chart tab, and a row of signal/filter lamps (MFI, Andean, UT Bot, plus every filter's pass/block state — including R:R) computed with the exact same logic the scanner uses to decide whether a trade actually opens.

**REST API** (all under `/api/`): `status`, `health`, `pairs` (GET/POST/DELETE), `chart`, `pulse`, `derivatives`, `spread`, `shadow` (lamp status), `components` (`?split=1&shadow=1`), `tp1sim` (POST), `compsim` (POST), `filtersim` (POST, background job), `smcsim` (POST, background job), `config/smc-overlay` (POST), `filter-stats` (GET; POST `filter-stats/reset`), `config` (GET full config; POST `mode`/`htf`/`tp1-sl-mode`/`entry-block`/`discord-notifications`/`scan-interval`/`onchain-interval`/`derivatives-enabled`/`derivatives-interval`/`utha`/`filters`/`chop`/`tpconfig`/`indicators`/`volume-profile`/`zones`/`colors`), `onchain`, `history/summary`, `history/records`, `ai/stats` (GET; POST `config/ai-filter`), `devices` (GET/POST/DELETE, plus `devices/test-push`), `ws-ticket`. **WebSocket** `/ws/live` (short-lived ticket auth) pushes `signal`, `tp1_hit`, `limit_filled`, `limit_cancelled`, `scan_tick`, and `config_changed` events.

---

## Indicator Parameters

Defaults below (all editable at runtime from the **web dashboard → Settings**, persisted in `indicator_config.json`):

| Parameter | Value | Description |
|---|---|---|
| ATR Period | 14 | Wilder's RMA — matches Pine Script `ta.atr()` |
| ATR Min/Max | 0.3% / 4.5% | Volatility filter range |
| CHOP Threshold | 1h: 55, 4h: 61.8 | Sideways market filter (per timeframe) |
| FRAMA Length | 22 | Fractal Adaptive MA period |
| FRAMA Multiplier | 2.1 | Channel width |
| MFI Length | 8 | Money Flow Index period |
| MFI Training | 800 | K-means clustering history |
| Andean Length | 23 | Andean Oscillator period |
| Andean Signal | 6 | Signal line smoothing |
| Confirmation Window | 3 | MFI + Andean must align within N bars |
| UT Sensitivity | 1.0 | UT Bot ATR multiplier |
| UT Period | 10 | UT Bot ATR period |
| Bollinger Period | 20 | Bollinger Bands length |
| Bollinger StdDev | 2.0 | Bollinger Bands standard deviation multiplier |
| S/R Pivot Window | 10 | Bars needed on each side to confirm a pivot |
| S/R Max Levels | 4 | Max support/resistance levels shown per side |
| Cooldown Bars | 2 | Min bars between signals per track |
| HTF Bias | 1D | Higher timeframe for trend filter |
| Max Hold Bars | 20 | Force-close after N bars |
| Max Leverage | 10x | Safety cap |
| SL Risk | 5% | Target risk per trade for leverage calc |
| SL MAE Percentile | 85% | Percentile of historical winning-trade MAE used for adaptive SL |
| SL MAE Buffer | 0.2% | Extra padding added on top of the MAE percentile |
| SL Min Distance | 0.1% | Minimum SL distance from entry, regardless of adaptive/ATR calculation |
| Min R:R | 1.5 | Minimum R:R required to open a signal; also the minimum R:R cap applied to TP2 |
| Hurst Window | 100 | Bars used to estimate the rolling Hurst exponent (filter off by default) |
| Hurst Min Deviation | 0.12 | Reject if `abs(hurst - 0.5) < this` (`trending_only`: if `hurst - 0.5 < this`). The estimate is Anis–Lloyd bias-corrected, so pure noise reads ≈0.5 at any window; the legacy uncorrected R/S read ≈0.58–0.61 on noise, which is why this value used to be set so high — turn off "Anis–Lloyd correction" in web Settings → Hurst Filter (or set env `HURST_BIAS_CORRECTION=0` as the first-boot default) to get that estimate back. Re-tune after switching: on the corrected scale a window of 100–150 with 0.05–0.08 is a sensible start, while windows under ~50 stay very noisy even when corrected (sd of H ≈ 0.35 at 21–23 bars) |
| Funding Rate Threshold | 0.05% | Funding rate beyond this (either direction) reads as "crowd one-sided" — contrarian bias against that side |
| OI Delta Threshold | 3% | Open interest change beyond this within one derivatives refresh window reads as a meaningful positioning shift, not routine noise |
| Combined Mult Cap | 1.20 | Hard cap on the on-chain × derivatives combined TP/SL multiplier, so the two independent sources can't compound past what either was calibrated for on its own |
| Spread SL-Eat Max | 15% | Order book spread filter: block if spread exceeds this fraction of the signal's own SL distance (live scan only, off by default) |
| Spread Anomaly Mult | 3.0x | Order book spread filter: block if spread exceeds this multiple of the pair's own rolling median spread (needs `Spread Min Samples` warm-up) |
| Spread Min Samples | 30 | Minimum warm-up samples per pair before the anomaly condition activates; the SL-eat condition needs no warm-up |
| Scan Interval | 60s | Scanner poll interval — 15/30/60/180s |
| On-chain Interval | 1h | On-chain data refresh interval — 15m/30m/1h |
| Derivatives Interval | 15m | Derivatives (funding/OI) data refresh interval — 15m/30m/1h |

---

## Adaptive TP / SL Logic

On startup the bot backtests 3000 historical bars per pair/timeframe using the **same adaptive TP logic as live** (`calculate_combined_tp`) to accumulate clean, consistently-trained MFE/MAE history — backtest and live signals are never trained on different TP distributions. Live signals then use percentiles of this distribution as TP/SL targets.

**Hybrid regime-aware TP logic:**
1. ≥10 signals in current market regime (TREND/CHAOS/NORMAL) → uses only regime signals
2. 5–9 regime signals → blends with general history at 0.85× discount
3. <5 regime signals → uses all signals with exit-type weighting
4. ATR cap: TP cannot exceed 2×ATR from entry

**Two-level TP:**
- **TP1** — statistical percentile of MFE, no R:R cap, closes 50% of the position
- **TP2** — same percentile logic but with a minimum R:R of 1.5, closes the remaining 50%
- If on-chain adjustment changes TP2, TP1 is recomputed proportionally so it never ends up past TP2

**SL after TP1:** once TP1 hits, SL moves to either breakeven (entry) or halfway to TP1 (configurable, live, from the web dashboard). A trade that closes this way is labeled `sl_after_tp1` — a distinct, partial-success outcome (weighted between a full "tp" and a full "sl" in the hit-rate/percentile calibration), not counted as a plain loss.

**Modes:**
- **Aggressive** (default): 75th percentile
- **Safe**: 50th percentile (median)

Fallback to fixed R:R 2.0 when fewer than 3 closed signals exist.

**TP hit-rate auto-adjust:** once at least 15 recent signals are recorded and `TP_AUTO_ADJUST` is on, the active percentile is nudged up or down automatically to keep the real hit-rate close to the configured target.

**Adaptive SL:** the stop is set from the 85th percentile of historical MAE on *winning* trades, plus a small fixed buffer. If there isn't enough history yet, SL falls back to the opposite FRAMA line.

**On-chain & derivatives adjustment:** when enabled, exchange-flow bias and market-wide sentiment from `onchain.py`, combined with funding rate + open interest bias from `derivatives.py` (futures only), can multiply TP/SL distances and shift leverage before the signal is finalized. The two sources' TP/SL multipliers are combined multiplicatively then hard-capped (`COMBINED_MULT_CAP = 1.20`) so they can't compound past what either alone was calibrated for; downstream safety caps also ensure the combined result can never push R:R below the configured minimum.

---

## Signal Logic (Pine Script parity)

All signals fire on the **last confirmed closed bar** (`iloc[-2]`) — no repainting.

**Filter chain for LONG:**
1. FRAMA direction = BULL
2. FRAMA slope > 0
3. CHOP index < threshold
4. ATR% within min/max range
5. HTF daily bias = BULL
6. No fake breakout (high > 10-bar high but closed below)
7. No liquidity sweep short
8. R:R ≥ 1.5 (`MIN_RR`)
9. Bar low above SL
10. *(off by default)* Hurst regime filter — direction-agnostic, rejects when the market reads as statistically close to a random walk
11. *(off by default; live scan path only, not backtestable)* Order book spread filter — rejects when the current spread eats too much of this signal's own SL distance, or reads anomalously wide vs. the pair's recent history

Each of steps 1–2, 3, 4, 5, 6, 7, 10, 11 can be individually toggled on/off from the web dashboard's Settings panel (Signal Filters) — the top-bar filter lamps reflect these toggles live.

**A-track** — MFI crosses oversold AND Andean crosses signal line within `LOOKBACK=3` bars.

**U-track** — UT Bot trailing stop crossover, only on new bar.


**UT Bot fix** — ATR always calculated from regular candles even in Heikin Ashi mode.

---

## Architecture

```
main.py (single asyncio event loop)
├── Discord bot (bot.start, optional — see "Running without Discord")
│   └── market_scanner (every 15–180s, configurable)
│       ├── get_htf_bias()              — cached 5 min per ticker
│       ├── safe_fetch_ohlcv()          — retry with exponential backoff
│       ├── check_signals()             — all indicators on iloc[-2]
│       │   ├── check_tp_sl_hit()       — every scan
│       │   ├── update_signal_mae_mfe() — saved immediately on change
│       │   ├── bars_in_trade++         — only on new bar
│       │   ├── R:R + bar guard         — skip bad signals
│       │   └── calculate_combined_tp() — hybrid regime-aware adaptive TP
│       ├── live TP1/TP2/SL check       — via fetch_ticker, catches intrabar hits
│       ├── send Discord embed          — only on new bar_time
│       ├── send Android push           — via Firebase Cloud Messaging
│       └── broadcast_event()           — pushes signal/tp1_hit/scan_tick to web dashboard over WebSocket
└── Web API (uvicorn, port 8585) — reads the same state/config, no duplicate fetches

SIGTERM/SIGINT → flush the signal history + position snapshot to mufca.db → close Discord connection → exit
```

---

## CI/CD

GitHub Actions builds a Docker image on push to `main` and deploys to TrueNAS Scale via SSH.

Required secrets: `TRUENAS_HOST`, `TRUENAS_USER`, `TRUENAS_SSH_KEY`.

## Versioning

The version lives in the `VERSION` file (`MAJOR.MINOR.PATCH`). Bump it in the same commit as the change:
patch for a fix, minor for a new feature, major for a breaking change. The dashboard top bar shows the running
version (hover for the commit), and an amber `⬆ vX.Y.Z available` badge appears once GitHub Actions has finished
building a newer image — then just update the container in TrueNAS.
