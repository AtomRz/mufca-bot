"""
discord_commands.py — all Discord !commands for MUFCA Bot.

🆕 Split out of bot.py (which was ~1600 lines in one file — Discord
commands, scanner, embed building, state all mixed together). This is a
clean code move, no command's logic changed.

IMPORTANT about accessing shared bot state:
`_exchange_ref`, `_onchain_bias_cache`, `_onchain_last_fetch` are module-level
variables in bot.py that the !mode/!onchain/!reset/!reset_cache commands
REASSIGN (not just mutate). A plain `from bot import _exchange_ref` would
copy the value once at import time and wouldn't track further reassignments
in bot.py — market_scanner would keep seeing the old value. That's why
qualified access `core.<name>` is used here (both for reading and writing)
instead of `global` + a bare name — an attribute assignment on the module is
visible from anywhere that imports that same module.

For `state`, `scan_stats`, `_state_locks`, `market_scanner`, `_tickers_lock`
a bare `global` isn't needed in principle — they're only ever mutated in
place (`dict[...] = ...`, `list.append(...)`, method calls), never reassigned
wholesale, so a reference to the object via `core.<name>` works equally
reliably for both reading and writing.
"""

import asyncio
import os
import re
import time
import logging
from datetime import datetime, timezone

import ccxt
import numpy as np
import discord

import app_version
import config as _cfg
from config import (
    TICKERS,
    TIMEFRAMES,
    MIN_TP_PCT,
    MAX_TP_PCT,
    CHOP_THRESHOLD,
    ATR_PERIOD,
    save_tickers,
    save_tp_config,
    save_mode,
    ONCHAIN_ENABLED,
)
from utils import safe_fetch_ohlcv, parse_ohlcv, validate_dataframe, format_price
from indicators import calculate_atr, calculate_frama
from volume_indicators import volume_flow_signal_v3
from signals import (
    check_signals, backtest_history, make_state, calculate_adaptive_sl, clear_htf_cache,
    run_tp1_mode_comparison, run_component_backtest, run_filter_ablation, run_filter_autotune,
    run_indicator_optimize, run_volume_autotune, run_autopsy, run_missedsim, FILTER_KEYS,
    run_history_reconcile, apply_history_reconcile, _RECONCILE_CACHE, run_raw_outcome_fill, run_components_fill,
)
import filter_stats
import history_backup
import history_tools
import candles
import storage
import volume_gate
import smc
from onchain import (
    get_onchain_bias, format_onchain_report, clear_onchain_cache_full,
    trace_exchange_wallets, verify_exchange_wallets,
)
import derivatives
import spread
import sim_jobs
import ai_filter
import news_feed
from state import (
    load_signals_history,
    save_signals_history,
    calculate_combined_tp,
    add_signal_record,
    clear_history_cache,
    get_signal_stats,
    analyze_confidence_components,
    cancel_open_records_for_ticker,
)
from embeds import build_embed, _flow_label

import bot as core  # 🆕 access to bot.py's shared runtime (see explanation above)

logger = logging.getLogger(__name__)

_bg_tasks: set = set()  # strong refs to fire-and-forget tasks (the loop only keeps weak ones)


def _cmd_lock(ticker: str, tf: str) -> asyncio.Lock:
    """The state lock for a ticker/tf. For an untracked pair a throwaway lock is
    returned instead of registering one — commands like !scan/!tp on a typo'd
    pair used to leave an orphan entry in core._state_locks every time."""
    lock = core._state_locks.get(ticker, {}).get(tf)
    if lock is not None:
        return lock
    if ticker in TICKERS:
        return core._state_locks.setdefault(ticker, {}).setdefault(tf, asyncio.Lock())
    return asyncio.Lock()


def _clamp_bars(n: int) -> int:
    """Same bounds as the web API's num_bars (300..20000)."""
    return max(300, min(20000, int(n)))


async def _stop_scanner_and_wait(timeout: float = 600.0) -> bool:
    """Stops the scanner loop and waits until its current iteration has ACTUALLY
    finished. Loop.stop() is graceful — a scan over several pairs can take far
    longer than the 1 s the old code slept, and meanwhile it kept writing to
    signals_history.json and mutating state."""
    core.market_scanner.stop()
    waited = 0.0
    while core.market_scanner.is_running():
        if waited >= timeout:
            return False
        await asyncio.sleep(0.5)
        waited += 0.5
    return True


async def _resume_scanner_when_stopped():
    """Restarts the scanner once a pending stop() has taken effect."""
    while core.market_scanner.is_running():
        await asyncio.sleep(1)
    try:
        core.market_scanner.start()
    except Exception as e:
        logger.error(f"Failed to resume scanner: {e}", exc_info=True)

# =====================================================================
# 💬  DISCORD COMMANDS
# =====================================================================

@core.bot.command(name="help", aliases=["?"])
async def help_cmd(ctx):
    """List of all MUFCA Bot commands."""
    lines = [
        f"**📖 MUFCA v{app_version.CURRENT_VERSION} — Commands**\n",

        "**📊 Monitoring**",
        "`!status`       — scanner status: pairs, A/U tracks, volume",
        "`!scan <pair> <tf>` — manual scan (e.g. `!scan BTC/USDT 1h`)",
        "`!history <pair> <tf>` — trade history (e.g. `!history BTC/USDT 4h`)",
        "`!signals <pair> <tf>` — signal statistics for a pair",
        "`!components [min_n] [split] [shadow] [live|backtest]` — does relative_strength/volume_profile actually correlate with outcome? (default min_n=30)",
        "`!tp1sim [pair] [tf] [bars]` — compare breakeven/25%/50%/75% SL-after-TP1 on real historical data (dry-run, doesn't touch live history/settings)",
        "`!structcheck [long|short] [live|backtest] [trend]` — would taking only structure-confirmed trades (volume_profile/relative_strength +5) have paid in net PnL? kept vs rejected, older/newer half, per pair",
        "`!compsim [pair] [tf] [bars] [min_n]` — !components analysis replayed on real historical data instead of waiting for live signals (dry-run)",
        "`!filtersim [pair] [tf] [bars]` — filter ablation on real historical data: each entry filter switched off/on one at a time vs the live setup (dry-run)",
        "`!smcsim [pair] [tf] [bars]` — Smart Money Concepts event study (sweeps, BOS/CHoCH, FVG, sweep→shift) vs. any-bar baseline on real history; research only, trades nothing",
        "`!autofilter [preview|run] [pair] [tf] [bars] [lenient]` — backtest every pair × timeframe, find the filter set with the best PnL for each and pin it ONLY if it also passes the checks (each changed filter helps alone in both windows + the walk-forward of re-tuning is robust); `preview` = report only; `!autofilter show|revert|clear`",
        "`!entry [<key> <mode>] [<pair> <tf> <key> <mode|inherit>]` — Entry switches (a_long / a_short / u_long / u_short; mode allow|trend|all): show, set the global one, or override it for one pair + timeframe",
        "`!volume [on|off|metric <bar|smooth|thin|how>|thr <x>|days <n>|live]` — low-volume (thin-liquidity) entry gate: status, switch, default metric/threshold, baseline window, live volume values per pair",
        "`!volfit [preview|run] [pair] [tf] [bars] [metric…]` — find the volume METRIC and threshold per pair × timeframe from history (bar/smooth/thin/how compared; train/test checked; nothing proven = gate off for that pair); `!volfit show|revert|clear`",
        "`!indoptim [pair] [tf] [bars] [trials=N]` — indicator optimizer: would other FRAMA/MFI/Andean/UT settings have traded better for this pair/timeframe? Preview only, with train/test + stability checks",
        "`!autopsy [pair] [tf] [bars] [swing=N]` — what the indicators showed at LOSING signals and at MISSED reversals (swings ≥ N×ATR, default 3): which states lose more, which turns got no signal and why. Measurement only, nothing is changed",
        "`!missedsim [pair] [tf] [bars] [swing=N]` — do the reversals no signal caught share a structure (trend length, volatility, volume, range sweep, value area, divergence, CHoCH, FVG, session)? Checked against ordinary bars and a plain bracket trade, early vs late window. Measurement only, nothing is changed",
        "`!htfsim [pair] [tf] [bars] [htf=4h,6h]` — which higher timeframe should the HTF filter use? Compares the current HTF with candidates (default 4h) and with the filter off, net PnL per pair/timeframe, older 60% vs newest 40%. Measurement only, nothing is changed",
        "`!trailsim [pair] [tf] [bars] [slip=0.03]` — exits after TP1: ATR trailing stops vs the fixed TP2, plus an exit grid (farther TP2 x higher stop after TP1). Replays the taken trades, net PnL per pair/timeframe, older 60% vs newest 40%, share of the gain from the 5 best trades. Measurement only, nothing is changed",
        "`!schedule [days <mon,tue,...|all>|holidays <on|off>]` — weekdays (UTC) and NYSE holidays on which the bot looks for NEW signals; off = no new signal opens, open trades are still managed",
        "`!confsim [pair] [tf] [bars] [delay=1m,5m,15m]` — would waiting for the live bar before entering beat entering at the signal close? Replays the taken trades on the stored 1m/5m/15m candles under skip-if-drifted / enter-only-if-in-favour rules, pooled over pairs, with a bootstrap interval and an early/late split. Measurement only, nothing is changed",
        "`!scalpsim [pair] [tf] [bars] [fee=0.10] [slip=0.01] [family=revert|trend|sweep|session|all] [maker]` — does a 5m/15m scalping entry logic earn money after fees and slippage? Mean-reversion fades (default), trend/pullback, liquidity sweeps (+FVG), NYSE-open range breakout; `maker` = best-case 0.03% fee, no slippage. Net PnL older 60% vs newest 40%. Measurement only, nothing is applied",
        "`!testnet [on|off|pair <ETH|BTC> <USDT, 0 = off>|days <mon,tue,...|all>|holidays <on|off>|test|status]` — Gate TESTNET (demo money) mirror of the A-/U-track trades: the switch, the margin per trade of each pair (0 = not traded) and the on-exchange stop check (leverage = the signal's recommended one), a keys/balance check, totals",
        "`!walkfwd [pair] [tf] [bars] [folds=N]` — rolling walk-forward check of the filter tuner (several train→test folds, stability of the pick) + audit of pinned sets on the bars since they were pinned; dry-run",
        "`!pinfilter <pair> <tf> chop=off slope=off` — set filters by hand for one pair/timeframe (`default` removes the pin)",
        "`!filterstats [pair] [tf]` / `!filterstats reset` — live funnel: how many raw signals each filter rejected (counters only)",
        "`!tp <pair> <tf>` — current adaptive TP",
        "`!chart <pair> <tf>` — candlestick chart with indicators (e.g. `!chart BTC 1h`)",
        "`!debug`        — extended debug information",
        "`!onchain`      — on-chain analysis (F&G, ETH flows)",
        "`!ethtrace [exchange] [min_eth]` — find an exchange's new wallets: big untracked counterparties of its tracked wallets (default Binance, 1000 ETH)",
        "`!ethverify [exchange] [min_eth]` — health check of an exchange's tracked wallets (active / stale) + add/review/skip verdicts for new candidates",
        "`!derivatives [pair]` — funding rate & open interest (futures only)",
        "`!spread [pair]` — order book spread + filter preview (warm-up mode until switched on)",
        "`!aistats [live|backtest|all]` — win rate / PnL of closed trades by Gemini verdict (approve / neutral / reject / none) and by news risk",
        "`!ai [test|on|off|grounding on|off|model <code>|timeout <s>]` — Gemini second-opinion settings; `test` checks the key, the model and the reply format (informational only, never blocks a signal)",
        "",

        "**⚙️ Settings**",
        "`!mode spot|futures` — switch trading mode",
        "`!htf <htf>` / `!htf <tf> <htf|default>` — HTF Bias timeframe: global (`!htf 4h`) or its own for one trading timeframe (`!htf 1h 4h`, `!htf 1h default` clears it)",
        "`!utha on|off`  — Heikin Ashi for UT Bot",
        "`!chop <tf> <val>` — CHOP threshold (e.g. `!chop 1h 55`)",
        "",

        "**📚 Adaptive TP**",
        "`!tpconfig`           — show the current TP config",
        "`!tpconfig mode safe` — safe mode (50th %ile)",
        "`!tpconfig mode aggressive` — aggressive mode (75th %ile)",
        "`!tpconfig percentile 70` — change the aggressive %ile",
        "`!tpconfig safe 45`   — change the safe %ile",
        "`!tpconfig limit 30`  — number of signals used for training",
        "`!tpconfig keep 150`  — records STORED per side (0 = automatic, 3 x limit); needed to deepen the history",
        "",

        "**💾 History backups / audit**",
        "`!backup [note]` — save a backup of the signal history now",
        "`!backups`       — list saved backups",
        "`!restore <id> [pair] [tf] [yes]` — restore a backup (preview without `yes`; open trades are kept, a safety copy is taken first)",
        "`!btaudit [pair] [tf] [bars]` — replay the current logic over real history and compare with the stored history (dry-run, writes nothing)",
        "`!btfill [fill|backfill|all] [yes]` — add the signals the last `!btaudit` found missing / older than the stored window (add-only, backup first)",
        "`!rawfill [pair] [tf] [bars] [yes]` — give stored backtest records raw_mfe/raw_mae from the real bars after entry (preview without `yes`, backup first)",
        "`!compfill [pair] [tf] [bars] [yes]` — give stored backtest records their confidence components (relative_strength / volume_profile) by replaying the current logic over real history (preview without `yes`, backup first)",
        "`!sources [tag yes]` — how many stored records are live / backtest; `tag` writes that origin into old records",
        "`!histsort [yes]` — put the history in date order (only reorders)",
        "`!histdedupe [yes]` — find (and with `yes` remove) records an audit added although the signal was already stored",
        "",

        "**📋 Pairs**",
        "`!pairs`        — list of active pairs",
        "`!add <pair>`   — add a pair (e.g. `!add SOL/USDT`)",
        "`!remove <pair>` — remove a pair",
        "`!delsignals <pair> [tf]` — delete a pair's signal history",
        "",

        "**🛠️ Utilities**",
        "`!forcerun`     — force-run the scanner",
        "`!reset`        — reset all state and history",
        "`!reset_cache`  — reset HTF, on-chain, and derivatives cache",
        "`!help` / `!?` — this help",
    ]
    # 🆕 FIX: was a single ctx.send(), unchunked — Discord hard-caps a
    # message at 2000 chars, and this list has grown past that (the
    # !components/!tp1sim additions were what tipped it over). Same
    # chunking pattern as !components/!tp1sim below.
    msg = "\n".join(lines)
    while msg:
        chunk = msg[:1900]
        if len(msg) > 1900:
            chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
        await ctx.send(chunk)
        msg = msg[len(chunk):].lstrip("\n")


@core.bot.command(name="status")
async def status_cmd(ctx):
    ha_status = "✅ ON" if _cfg.UT_HEIKIN_ASHI else "❌ OFF"
    lines = [
        f"**MUFCA v{app_version.CURRENT_VERSION} — Scanner Status**\n",
        f"🧬 HTF Bias: **{_cfg.htf_summary()}**\n",
        f"🕯️ UT Bot Heikin Ashi: **{ha_status}**\n",
        f"📚 Adaptive TP: last **{_cfg.SIGNAL_HISTORY_LIMIT}** signals | **{(_cfg.SAFE_TP_PERCENTILE if _cfg.USE_SAFE_TP else _cfg.TP_PERCENTILE)*100:.0f}th** percentile ({'SAFE 🛡️' if _cfg.USE_SAFE_TP else 'AGGRESSIVE ⚡'})\n",
    ]
    exchange = core._exchange_ref
    for ticker in list(TICKERS):  # copy: awaits below can interleave with !add/!remove
        for tf in TIMEFRAMES:
            st = core.state.get(ticker, {}).get(tf)
            if st is None:
                break  # pair removed while this command was running
            last = st["last_bar_time"]
            # 🆕 FIX: Handle both int and string timestamps
            ts = "no data"
            if last is not None:
                try:
                    ts_val = int(last)
                    ts = f"<t:{ts_val // 1000}:R>"
                except (ValueError, TypeError):
                    ts = str(last)
            a_trade = st.get("a_active_trade")
            u_trade = st.get("u_active_trade")

            # Only show a position if both the flag AND active_trade are set.
            # If only the flag is set with no trade — that's a desync, show a warning.
            a_flag = "LONG" if st["a_in_long"] else "SHORT" if st["a_in_short"] else None
            u_flag = "LONG" if st["u_in_long"] else "SHORT" if st["u_in_short"] else None

            # 🆕 FIX BUG-HI001: removed a double assignment to a_pos.
            # Before: a_pos = f"⚠️{a_flag}" → then a_pos = "—" (overwriting it!)
            # Now: a single assignment with an informative message.
            async with _cmd_lock(ticker, tf):
                if a_flag and not a_trade:
                    logger.warning(f"[STATE] A-track desync fixed for {ticker} {tf}")
                    core.state[ticker][tf]["a_in_long"] = False   # auto-heal
                    core.state[ticker][tf]["a_in_short"] = False
                    a_pos = f"⚠️{a_flag} (fixed)"  # ← single assignment, user sees the warning
                else:
                    a_pos = a_flag or "—"

                # 🆕 FIX BUG-HI001: same fix for the U-track
                if u_flag and not u_trade:
                    logger.warning(f"[STATE] U-track desync fixed for {ticker} {tf}")
                    core.state[ticker][tf]["u_in_long"] = False   # auto-heal
                    core.state[ticker][tf]["u_in_short"] = False
                    u_pos = f"⚠️{u_flag} (fixed)"  # ← same fix for the U-track
                else:
                    u_pos = u_flag or "—"
            trade_info = ""
            if a_trade:
                trade_info += f" | 🎯[A] {a_trade['side'].upper()} @ ${format_price(a_trade['entry'])}"
            if u_trade:
                trade_info += f" | 🎯[U] {u_trade['side'].upper()} @ ${format_price(u_trade['entry'])}"

            # 🆕 Volume info
            vol_info = ""
            if exchange:
                try:
                    bars = await safe_fetch_ohlcv(exchange, ticker, tf, limit=50)
                    if bars and len(bars) >= 25:
                        df_v = parse_ohlcv(bars)
                        vol_data = volume_flow_signal_v3(df_v.iloc[:-1])  # closed bars only (the last row is still forming)
                        vol_flow = vol_data["flow"]
                        vol_emoji = "🟢" if vol_flow == "inflow" else "🔴" if vol_flow == "outflow" else "⚪"
                        vol_info = f" | {vol_emoji} {_flow_label(vol_flow)} RV:{vol_data['rel_vol']:.1f}x"
                except Exception:
                    pass

            lines.append(f"• `{ticker}` `{tf}` — bar: {ts} | A: **{a_pos}** | U: **{u_pos}**{trade_info}{vol_info}")

    # 🆕 FIX: used to cut the message at 1900 chars ("... (truncated)") — with a
    # few pairs × timeframes the tail pairs simply vanished from !status.
    await _send_chunked(ctx, "\n".join(lines))

@core.bot.command(name="scan")
async def scan_cmd(ctx, ticker: str = "BTC/USDT", tf: str = "1h"):
    ticker = ticker.upper()
    tf = tf.lower()

    if tf not in TIMEFRAMES:
        await ctx.send(f"❌ Unknown timeframe. Available: {', '.join(TIMEFRAMES)}")
        return

    await ctx.send(f"🔍 Scanning `{ticker}` `{tf}`…")

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Exchange not initialized")
        return

    # 🆕 FIX: Use lock during scan command
    async with _cmd_lock(ticker, tf):
        # ✅ FIXED: use a temporary state so we don't mutate the real one
        temp_state = make_state()
        try:
            signals, bar_time, regime, lev = await check_signals(exchange, ticker, tf, temp_state, dry_run=True)
        except Exception as e:
            logger.error(f"Manual scan error: {e}", exc_info=True)
            await ctx.send(f"❌ Scan error: {e}")
            return

    # 🆕 Fetch df for volume info
    bars = await safe_fetch_ohlcv(exchange, ticker, tf, limit=100)
    df = parse_ohlcv(bars) if bars else None

    if signals:
        for sig_type, price, reg, leverage, bt, conf, sl, tp, tp1, risk, stats, tp_desc in signals:
            embed = build_embed(ticker, tf, sig_type, price, reg, leverage, conf, sl, tp, tp1, risk, stats, tp_desc, df)
            await ctx.send(embed=embed)
    else:
        # 🆕 Show volume info even when no signal
        vol_info = ""
        try:
            if df is not None and len(df) >= 35:
                vol_data = volume_flow_signal_v3(df.iloc[:-1])  # closed bars only
                vol_flow = vol_data["flow"]
                vol_emoji = "🟢" if vol_flow == "inflow" else "🔴" if vol_flow == "outflow" else "⚪"
                vol_info = f" | {vol_emoji} Vol:{_flow_label(vol_flow)} RV:{vol_data['rel_vol']:.1f}x"
        except Exception as e:
            logger.debug(f"Volume info error in build_embed: {e}")
        await ctx.send(f"⏳ No signals for `{ticker}` `{tf}`. Regime: **{regime}**{vol_info}")

@core.bot.command(name="pairs")
async def pairs_cmd(ctx):
    if not TICKERS:
        await ctx.send("📭 Pair list is empty.")
        return
    lines = ["**📋 Scanned Pairs:**\n"]
    for t in TICKERS:
        lines.append(f"• `{t}`")
    msg = "\n".join(lines)
    while msg:
        chunk = msg[:1900]
        if len(msg) > 1900:
            chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
        await ctx.send(chunk)
        msg = msg[len(chunk):].lstrip("\n")

@core.bot.command(name="add")
async def add_cmd(ctx, ticker: str = ""):
    if not ticker:
        await ctx.send("❌ Please specify a pair. Example: `!add SOL/USDT`")
        return
    ticker = ticker.upper()
    if ticker in TICKERS:
        await ctx.send(f"⚠️ `{ticker}` is already in the list.")
        return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Exchange not initialized")
        return

    await ctx.send(f"🔍 Checking `{ticker}` on Gate.io…")
    try:
        markets = await asyncio.to_thread(exchange.load_markets)
        if ticker not in markets:
            await ctx.send(f"❌ Pair `{ticker}` not found on Gate.io.")
            return
    except Exception as e:
        await ctx.send(f"❌ Check failed: {e}")
        return

    async with core._tickers_lock:
        # 🆕 FIX: re-check under the lock — two concurrent !add (or !add + web
        # add) both passed the early check while awaiting load_markets and then
        # appended the same pair twice.
        if ticker in TICKERS:
            await ctx.send(f"⚠️ `{ticker}` is already in the list.")
            return
        TICKERS.append(ticker)
        core.state[ticker] = {tf: make_state() for tf in TIMEFRAMES}

    # 🆕 FIX: Ensure locks for new ticker
    if ticker not in core._state_locks:
        core._state_locks[ticker] = {}
    for tf in TIMEFRAMES:
        if tf not in core._state_locks[ticker]:
            core._state_locks[ticker][tf] = asyncio.Lock()

    # ✅ FIXED: persist via the config function
    save_tickers(TICKERS)

    # ✅ FIXED: run a backtest for the new pair
    await ctx.send(f"🔄 Running backtest for `{ticker}`...")
    total = 0
    for tf in TIMEFRAMES:
        try:
            count = await asyncio.to_thread(backtest_history, exchange, ticker, tf, 3000)
            total += count
            await asyncio.sleep(0.3)
        except Exception as e:
            logger.error(f"Backtest error for {ticker} {tf}: {e}")

    await ctx.send(f"✅ `{ticker}` added! Backtest: {total} signals. Scanning: {' | '.join(TICKERS)}")

@core.bot.command(name="remove")
async def remove_cmd(ctx, ticker: str = ""):
    if not ticker:
        await ctx.send("❌ Please specify a pair. Example: `!remove SOL/USDT`")
        return
    ticker = ticker.upper()
    if ticker not in TICKERS:
        await ctx.send(f"⚠️ `{ticker}` is not in the list.")
        return
    if len(TICKERS) == 1:
        await ctx.send("❌ Cannot remove the last pair.")
        return

    async with core._tickers_lock:
        TICKERS.remove(ticker)
        if ticker in core.state:
            del core.state[ticker]
        if ticker in core._state_locks:
            del core._state_locks[ticker]

    save_tickers(TICKERS)

    # Drop the ticker's derivatives TTL cache + OI baseline too, otherwise a
    # later !add re-add reuses the stale pre-removal baseline and the first
    # OI-delta reading after re-adding is computed against the wrong point
    # in time.
    derivatives.clear_ticker_cache(ticker)
    spread.clear_ticker_cache(ticker)
    dropped_pins = _cfg.drop_ticker_filter_overrides(ticker)
    dropped_vol = _cfg.drop_ticker_volume_thresholds(ticker)
    # A trade open on this pair is no longer tracked once its state is gone: close its
    # history record honestly as 'cancelled' (history itself is kept, see !delsignals).
    cancelled_open = cancel_open_records_for_ticker(ticker)

    await ctx.send(f"🗑️ `{ticker}` removed. Remaining: {' | '.join(TICKERS)}"
                   + (f" ⚠️ {cancelled_open} open signal(s) were no longer tracked and are marked cancelled." if cancelled_open else "")
                   + (" Its pinned filter sets were dropped too." if dropped_pins else "")
                   + (" Its pinned volume thresholds were dropped too." if dropped_vol else ""))

@core.bot.command(name="delsignals")
async def delsignals_cmd(ctx, ticker: str = "", tf: str = "", confirm: str = ""):
    """Deletes the signal history for a specific pair.

    !delsignals SOL/USDT           — preview (all timeframes)
    !delsignals SOL/USDT yes       — delete all timeframes
    !delsignals SOL/USDT 1h        — preview (1h only)
    !delsignals SOL/USDT 1h yes    — delete 1h only

    🆕 The `!remove` command only clears TICKERS/live-state, but does NOT
    touch signals_history.json — after removing a pair from scanning, its
    adaptive TP/SL statistics kept hanging around in the history file. This
    command closes that gap on a per-pair basis, without a full !reset.
    """
    if not ticker:
        await ctx.send("❌ Please specify a pair. Example: `!delsignals SOL/USDT` or `!delsignals SOL/USDT 1h`")
        return
    ticker = ticker.upper()

    # Support "!delsignals SOL/USDT yes" (tf omitted, confirm arrives as the second argument)
    if tf.lower() == "yes":
        confirm, tf = tf, ""

    history = load_signals_history()
    if ticker not in history:
        await ctx.send(f"⚠️ No signal history found for `{ticker}`.")
        return

    if tf and tf not in history[ticker]:
        available = ", ".join(history[ticker].keys())
        await ctx.send(f"⚠️ No signal history found for `{ticker}` `{tf}`. Available: {available}")
        return

    scope = f"`{ticker}` `{tf}`" if tf else f"`{ticker}` (all timeframes)"
    tf_suffix = f" {tf}" if tf else ""

    if confirm.lower() != "yes":
        counts = {
            k: len(v.get("long", [])) + len(v.get("short", []))
            for k, v in ([(tf, history[ticker][tf])] if tf else history[ticker].items())
        }
        total = sum(counts.values())
        await ctx.send(
            f"⚠️ This will DELETE {total} signal record(s) for {scope}!\n"
            f"To confirm, type: `!delsignals {ticker}{tf_suffix} yes`"
        )
        return

    backup_id = history_backup.safe_pre_backup("pre-delete", f"before !delsignals {ticker} {tf}".strip())

    if tf:
        del history[ticker][tf]
        if not history[ticker]:
            del history[ticker]
    else:
        del history[ticker]

    save_signals_history(history)
    await ctx.send(f"🗑️ Signal history for {scope} deleted. "
                   + (f"Safety backup: `{backup_id}` (`!restore {backup_id}`)." if backup_id
                      else "⚠️ The safety backup could NOT be written."))

# =====================================================================
# 💾  HISTORY BACKUPS + BACKTEST AUDIT (web twin: the "Backup" tab)
# =====================================================================
async def _send_long(ctx, msg: str):
    while msg:
        chunk = msg[:1900]
        if len(msg) > 1900:
            chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
        await ctx.send(chunk)
        msg = msg[len(chunk):].lstrip("\n")


@core.bot.command(name="backup")
async def backup_cmd(ctx, *, note: str = ""):
    """Saves a manual backup of the signal history (never deleted automatically)."""
    try:
        meta = history_backup.create_backup("manual", note)
    except Exception as e:
        logger.error(f"backup command error: {e}", exc_info=True)
        await ctx.send(f"❌ Backup failed: {e}")
        return
    await ctx.send(f"💾 Backup `{meta['id']}` saved: {meta['records']} records "
                   f"({meta['closed']} closed, {meta['open']} open), {meta['size_bytes'] // 1024} KB.\n"
                   f"Restore with `!restore {meta['id']}`.")


@core.bot.command(name="backups")
async def backups_cmd(ctx):
    """Lists saved backups, newest first."""
    metas = history_backup.list_backups()
    if not metas:
        await ctx.send("No backups yet. `!backup [note]` makes one.")
        return
    lines = [f"**💾 History backups** ({len(metas)}; automatic ones: newest {_cfg.HISTORY_BACKUP_KEEP_AUTO} kept)"]
    for m in metas[:15]:
        note = f" — {m['label']}" if m.get("label") else ""
        lines.append(f"`{m['id']}` · {m['kind']} · {m['records']} rec ({m['closed']} closed, {m['open']} open){note}")
    if len(metas) > 15:
        lines.append(f"…and {len(metas) - 15} older (see the web Backup tab)")
    lines.append("Restore: `!restore <id>`")
    await _send_long(ctx, "\n".join(lines))


@core.bot.command(name="candles")
async def candles_cmd(ctx):
    """Status of the local candle database: bars stored per pair/timeframe, the span, and gaps."""
    rows = candles.coverage()
    if not rows:
        await ctx.send("🗄️ The candle database is empty — the collector fills it a few seconds after start-up "
                       "(first pass pulls everything Gate still serves).")
        return
    lines = [f"**🗄️ Candle database** ({candles.db_size_bytes() / 1_048_576:.1f} MB)"]
    for r in rows:
        first = datetime.fromtimestamp(r["first_ts"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        last = datetime.fromtimestamp(r["last_ts"] / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
        gaps = f" · ⚠️ {r['gaps']} gap(s)" if r["gaps"] else ""
        lines.append(f"`{r['ticker']} {r['tf']}` ({r['market']}): {r['bars']:,} bars · {first} → {last} UTC{gaps}")
    await _send_long(ctx, "\n".join(lines))


@core.bot.command(name="restore")
async def restore_cmd(ctx, backup_id: str = "", *args):
    """!restore <id> [pair] [tf] [yes] - preview without `yes`."""
    if not backup_id:
        await ctx.send("Usage: `!restore <id> [pair] [tf] [yes]` — ids: `!backups`")
        return
    confirm = any(a.lower() == "yes" for a in args)
    ticker = next((a.upper() for a in args if "/" in a), None)
    tf = next((a for a in args if a in TIMEFRAMES), None)
    try:
        detail = history_backup.backup_detail(backup_id)
        rows = [r for r in detail["rows"]
                if (not ticker or r["ticker"] == ticker) and (not tf or r["tf"] == tf)]
        if not confirm:
            lines = [f"⚠️ This replaces the stored history"
                     f"{' of ' + ticker if ticker else ''}{' ' + tf if tf else ''} with backup `{backup_id}`.",
                     "Open trades stay as they are; a safety copy of the current history is taken first.",
                     "", "records now → in backup:"]
            for r in rows:
                if r["now"] != r["backup"] or r["now_live"] != r["backup_live"]:
                    lines.append(f"`{r['ticker']} {r['tf']} {r['side']}`: {r['now']} → {r['backup']} "
                                 f"(live {r['now_live']} → {r['backup_live']})")
            if len(lines) == 4:
                lines.append("no differences in record counts")
            lines.append(f"\nTo confirm: `!restore {backup_id}{' ' + ticker if ticker else ''}{' ' + tf if tf else ''} yes`")
            await _send_long(ctx, "\n".join(lines))
            return
        result = history_backup.restore_backup(backup_id, ticker, tf)
        await ctx.send(f"♻️ Restored `{backup_id}`: {result['records']} records, {result['open_kept']} open trade record(s) kept.\n"
                       f"Undo with `!restore {result['pre_restore_backup']} yes`.")
    except history_backup.BackupError as e:
        await ctx.send(f"❌ {e}")
    except Exception as e:
        logger.error(f"restore command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


@core.bot.command(name="sources")
async def sources_cmd(ctx, action: str = "", confirm: str = ""):
    """!sources - origin of the stored records; `!sources tag yes` writes the inferred origin into old records."""
    try:
        if action.lower() == "tag":
            if confirm.lower() != "yes":
                summ = history_tools.source_summary(load_signals_history())
                await ctx.send(f"This writes the inferred origin into {summ['untagged']} record(s) that have none "
                               f"(nothing else changes, a safety backup is taken first). To confirm: `!sources tag yes`")
                return
            pre = history_backup.create_backup("pre-tag", "before tagging record sources")
            history = load_signals_history()
            res = history_tools.tag_sources(history)
            if res["tagged"]:
                save_signals_history(history)
            await ctx.send(f"🏷️ Tagged {res['tagged']} record(s) {res['by_source']}; {res['unknown']} could not be told. "
                           f"Safety backup: `{pre['id']}`.")
            return
        summ = history_tools.source_summary(load_signals_history())
        lines = ["**🏷️ Origin of stored records**",
                 " · ".join(f"{k}: {v}" for k, v in sorted(summ["total"].items())) or "history is empty",
                 f"{summ['untagged']} record(s) have no tag yet (origin inferred: "
                 + ", ".join(f"{k} {v}" for k, v in sorted(summ['by_basis'].items()) if k != 'tag') + ")"]
        if summ["untagged"]:
            lines.append("`!sources tag yes` writes the inferred origin into them.")
        await _send_long(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"sources command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


@core.bot.command(name="histdedupe")
async def histdedupe_cmd(ctx, confirm: str = ""):
    """!histdedupe [yes] - duplicates an audit added (never touches the original record)."""
    try:
        info = history_tools.count_added_duplicates(load_signals_history())
        if not info["duplicates"]:
            await ctx.send("✅ No duplicate audit additions found.")
            return
        if confirm.lower() != "yes":
            rows = ", ".join(f"{r['ticker']} {r['tf']} {r['side']}: {r['n']}" for r in info["rows"][:12])
            await ctx.send(f"Found **{info['duplicates']}** record(s) added by an audit although the same signal was already stored "
                           f"({rows}). Only those copies would be removed, the originals stay; a safety backup is taken first.\n"
                           f"To confirm: `!histdedupe yes`")
            return
        pre = history_backup.create_backup("pre-dedupe", "before removing duplicate audit additions")
        history = load_signals_history()
        removed = history_tools.remove_added_duplicates(history)
        if removed:
            save_signals_history(history)
        await ctx.send(f"🧹 Removed {removed} duplicate(s). Safety backup: `{pre['id']}`.")
    except Exception as e:
        logger.error(f"histdedupe command error: {e}", exc_info=True)
        await ctx.send(f"❌ Nothing changed: {e}")


@core.bot.command(name="histsort")
async def histsort_cmd(ctx, confirm: str = ""):
    """!histsort [yes] - put the history in date order (only reorders, nothing is removed)."""
    try:
        info = history_tools.count_unsorted(load_signals_history())
        if not info["slots"]:
            await ctx.send("✅ History is already in date order.")
            return
        if confirm.lower() != "yes":
            await ctx.send(f"**{info['slots']}** side list(s) are not in date order. Sorting only reorders them; "
                           f"a safety backup is taken first.\nTo confirm: `!histsort yes`")
            return
        pre = history_backup.create_backup("pre-sort", "before sorting the history by date")
        history = load_signals_history()
        n = history_tools.sort_history(history)
        if n:
            save_signals_history(history)
        await ctx.send(f"🗓️ Sorted {n} list(s). Safety backup: `{pre['id']}`.")
    except Exception as e:
        logger.error(f"histsort command error: {e}", exc_info=True)
        await ctx.send(f"❌ Nothing changed: {e}")


@core.bot.command(name="btaudit", aliases=["histaudit"])
async def btaudit_cmd(ctx, ticker: str = "", tf: str = "", num_bars: int = 6000):
    """
    Replays the CURRENT signal logic over real history (dry-run backtests) and compares
    every simulated signal with the stored signal history. Writes nothing.

      !btaudit                       every tracked pair x timeframe, 6000 bars
      !btaudit ETH/USDT 4h 9000      one pair/timeframe, more history

    Reports per pair/timeframe/side/track: matched, MISSED (inside the stored window - the
    history lacks a signal the current logic gives), OLDER (before the stored window -
    could deepen the history), and stored records the backtest does not reproduce.
    Then `!btfill` can add the missing ones.
    """
    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    num_bars = _clamp_bars(num_bars)
    scope_tickers = [ticker.upper()] if ticker else list(TICKERS)
    scope_tfs = [tf.lower()] if tf else list(TIMEFRAMES)
    for t in scope_tickers:
        if t not in TICKERS:
            await ctx.send(f"❌ `{t}` is not a tracked pair.")
            return
    for f in scope_tfs:
        if f not in TIMEFRAMES:
            await ctx.send(f"❌ `{f}` is not a tracked timeframe.")
            return
    try:
        report = await _run_sim_job(
            ctx, "reconcile", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "tolerance_bars": 2},
            lambda progress: run_history_reconcile(exchange, scope_tickers, scope_tfs, num_bars, 2, progress=progress),
            intro=f"⏳ Auditing the history: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars each. Nothing is written.",
        )
        if report is None:
            return
        tot = report["totals"]
        lines = [f"**🔍 Backtest audit** ({num_bars} bars requested per pair/tf)",
                 f"backtest signals **{tot['backtest']}** · matched **{tot['matched']}** · "
                 f"MISSED inside the stored window **{tot['missed']}** · older than the window **{tot['older']}**",
                 f"stored but not reproduced: live-only {tot['live_only']} · stale backtest {tot['stale_backtest']} · "
                 f"outside the tested range {tot['outside']} · outcome changed {tot['changed']}", ""]
        short = [c for c in report["bar_coverage"] if c["got"] < num_bars]
        if short:
            lines.append("⚠️ Bars requested vs received: " + ", ".join(f"{c['ticker']} {c['tf']} {c['got']}/{num_bars}" for c in short))
        for sl in report["slots"]:
            for row in sl["rows"]:
                if row["missed"] or row["older"] or row["stale_backtest"] or row["changed"] or row["live_only"]:
                    lines.append(f"`{sl['ticker']} {sl['tf']} {row['side']} {row['track']}`: bt {row['backtest']} · stored {row['stored']} · "
                                 f"matched {row['matched']} · missed {row['missed']} · older {row['older']} · "
                                 f"live-only {row['live_only']} · stale {row['stale_backtest']} · changed {row['changed']}")
            for m in sl["missed"][:5]:
                lines.append(f"   missed: {m['ts'][:16]} {m['track']} → {m['exit_type']} {m['moved_pct']:+.2f}%")
        if tot["missed"] or tot["older"]:
            lines.append("")
            if tot["missed"]:
                lines.append("`!btfill fill yes` adds the MISSED ones inside the stored window.")
            if tot["older"]:
                lines.append(f"`!btfill backfill yes` adds the OLDER ones — needs room: {report['keep']} records are stored per side "
                             f"(`!tpconfig keep N` raises it; the training window does not change).")
            lines.append("Add-only, a safety backup is taken first. The audit stays available for 1 hour.")
        if tot["stale_backtest"]:
            lines.append(f"`!btprune yes` REMOVES the {tot['stale_backtest']} stale backtest record(s) (`!btprune all yes` also adds the missed/older ones).")
        else:
            lines.append("Nothing to add.")
        lines.append("Note: live records differ from a backtest by design (spread/derivatives gates, intrabar check, exact entry moment) — "
                     "'live-only' is not an error. Signals found later in time can shift after an earlier difference (one position per track).")
        await _send_long(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"btaudit command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


@core.bot.command(name="btprune")
async def btprune_cmd(ctx, *args: str):
    """!btprune [fill|backfill|all] [yes] - REMOVES the stale backtest records the last !btaudit found
    (stored backtest signals the current logic no longer produces); with fill/backfill/all it also
    adds the missed/older ones in the same step (rebuild). Live records are never removed.
    Preview without `yes`; a safety backup is taken first."""
    words = [a.lower() for a in args]
    confirm = "yes" in words
    what = next((w for w in words if w in ("fill", "backfill", "all")), "")
    if any(w not in ("fill", "backfill", "all", "yes") for w in words):
        await ctx.send("Usage: `!btprune [fill|backfill|all] [yes]` — run `!btaudit` first.")
        return
    cache = _RECONCILE_CACHE
    if not cache:
        await ctx.send("❌ No audit available — run `!btaudit` first (an audit stays valid for 1 hour).")
        return
    do_fill, do_backfill = what in ("fill", "all"), what in ("backfill", "all")
    stale = sum(len(keys) for sl in cache["slots"] for keys in (sl.get("_stale") or {}).values())
    missed = sum(r["missed"] for sl in cache["slots"] for r in sl["rows"])
    older = sum(r["older"] for sl in cache["slots"] for r in sl["rows"])
    if confirm is False:
        await ctx.send(f"This REMOVES {stale} stale backtest record(s) (closed backtest-origin signals the current logic no longer "
                       f"produces; live records stay) and adds {missed if do_fill else 0} missed + {older if do_backfill else 0} older. "
                       f"A safety backup is taken first.\nTo confirm: `!btprune {what + ' ' if what else ''}yes`")
        return
    try:
        res = apply_history_reconcile(cache.get("id"), do_fill, do_backfill, True)
    except ValueError as e:
        await ctx.send(f"❌ {e}")
        return
    except Exception as e:
        logger.error(f"btprune command error: {e}", exc_info=True)
        await ctx.send(f"❌ Nothing changed: {e}")
        return
    msg = (f"✅ Removed **{res['pruned']}** stale record(s), added **{res['added']}** "
           f"({res['filled']} fill + {res['backfilled']} backfill). Safety backup: `{res['backup_id']}`.")
    if res["no_room"]:
        msg += f"\n⚠️ {res['no_room']} more did not fit ({res['keep']} stored per side) — `!tpconfig keep N` raises the limit."
    if not (do_fill or do_backfill):
        msg += "\nThe audit is still valid: `!btfill all yes` adds the missed/older signals."
    await ctx.send(msg)


@core.bot.command(name="btfill")
async def btfill_cmd(ctx, what: str = "", confirm: str = ""):
    """!btfill [fill|backfill|all] [yes] - adds the signals the last !btaudit found (preview without `yes`)."""
    what = what.lower()
    if what == "yes":
        what, confirm = "", "yes"
    if what not in ("fill", "backfill", "all"):
        await ctx.send("Usage: `!btfill fill|backfill|all [yes]` — run `!btaudit` first.")
        return
    cache = _RECONCILE_CACHE
    if not cache:
        await ctx.send("❌ No audit available — run `!btaudit` first (an audit stays valid for 1 hour).")
        return
    do_fill, do_backfill = what in ("fill", "all"), what in ("backfill", "all")
    missed = sum(r["missed"] for sl in cache["slots"] for r in sl["rows"])
    older = sum(r["older"] for sl in cache["slots"] for r in sl["rows"])
    if confirm.lower() != "yes":
        await ctx.send(f"This adds up to {missed if do_fill else 0} missed + {older if do_backfill else 0} older signal(s) "
                       f"(add-only, max {_cfg.history_keep()} stored per side, a safety backup is taken first).\n"
                       f"To confirm: `!btfill {what} yes`")
        return
    try:
        res = apply_history_reconcile(cache.get("id"), do_fill, do_backfill)
    except ValueError as e:
        await ctx.send(f"❌ {e}")
        return
    except Exception as e:
        logger.error(f"btfill command error: {e}", exc_info=True)
        await ctx.send(f"❌ Nothing changed: {e}")
        return
    msg = (f"✅ Added **{res['added']}** signal(s): {res['filled']} fill + {res['backfilled']} backfill. "
           f"Safety backup: `{res['backup_id']}`.")
    if res["no_room"]:
        msg += (f"\n⚠️ {res['no_room']} more did not fit ({res['keep']} stored per side) — "
                f"`!tpconfig keep N` raises the limit, then run `!btaudit` again.")
    await ctx.send(msg)


async def _parse_fill_args(ctx, args, cmd: str):
    """Shared by !rawfill / !compfill: `[pair] [tf] [bars] [yes]` in any order.
    Returns (apply, ticker, tf, num_bars), or None after telling the user what was wrong."""
    apply = False
    ticker = tf = ""
    num_bars = 6000
    for a in args:
        low = a.lower()
        if low == "yes":
            apply = True
        elif a.upper() in TICKERS:
            ticker = a.upper()
        elif low in TIMEFRAMES:
            tf = low
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}`. Usage: `!{cmd} [pair] [tf] [bars] [yes]`")
            return None
    return apply, ticker, tf, num_bars


@core.bot.command(name="rawfill")
async def rawfill_cmd(ctx, *args: str):
    """
    !rawfill [pair] [tf] [bars] [yes] - gives the STORED backtest records (the bootstrap
    backtest and anything added by !btfill) raw_mfe / raw_mae, computed from the real
    bars that followed each entry. Without `yes` it only reports how many records
    would get them and writes nothing.

      !rawfill                      every tracked pair x timeframe, 6000 bars
      !rawfill ETH/USDT 4h 9000     one pair/timeframe, more history
      !rawfill yes                  apply (a safety backup is taken first)

    Only the two raw_* fields are written, and only where missing; live records and
    max_favorable_pct / max_adverse_pct (what adaptive TP/SL reads) are never touched.
    `bars` must reach back past the oldest stored record, or those records are
    reported as "no bars".
    """
    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return

    parsed = await _parse_fill_args(ctx, args, "rawfill")
    if parsed is None:
        return
    apply, ticker, tf, num_bars = parsed
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)

    try:
        report = await _run_sim_job(
            ctx, "rawfill", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "apply": apply},
            lambda progress: run_raw_outcome_fill(exchange, scope_tickers, scope_tfs, num_bars, apply, progress=progress),
            intro=(f"⏳ {'Filling' if apply else 'Checking'} raw_mfe/raw_mae on stored backtest records: "
                   f"{len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars each."
                   f"{'' if apply else ' Nothing is written.'}"),
        )
        if report is None:
            return
        tot = report["totals"]
        lines = [f"**📈 raw_mfe / raw_mae for backtest records** (window = {report['max_hold_bars']} bars after entry)",
                 f"backtest records without them: **{tot['candidates']}** · "
                 f"{'filled' if report['applied'] else 'can be filled'}: **{tot['filled']}** · "
                 f"already had them: {tot['already']}",
                 f"skipped: no bars {tot['no_bars']} (older than the fetched history) · "
                 f"window not complete yet {tot['incomplete']} · entry does not match the bar {tot['mismatch']}"]
        short = [c for c in report["bar_coverage"] if c["got"] < num_bars]
        if short:
            lines.append("⚠️ Bars requested vs received: " + ", ".join(f"{c['ticker']} {c['tf']} {c['got']}/{num_bars}" for c in short))
        for s in report["slots"]:
            if s["candidates"]:
                lines.append(f"`{s['ticker']} {s['tf']}`: {s['candidates']} to fill · {s['filled']} ok · "
                             f"no bars {s['no_bars']} · incomplete {s['incomplete']} · mismatch {s['mismatch']}")
        lines.append("")
        if report["applied"]:
            lines.append(f"✅ Written. Safety backup: `{report['backup_id']}`. Run `!components backtest` to see it.")
        elif tot["filled"]:
            lines.append(f"To write it: `!rawfill{' ' + ticker if ticker else ''}{' ' + tf if tf else ''} {num_bars} yes` "
                         f"(only raw_mfe/raw_mae are added, a safety backup is taken first).")
        else:
            lines.append("Nothing to fill.")
        if tot["no_bars"]:
            lines.append("Records with no bars are older than the fetched history — raise `bars` to reach them.")
        await _send_long(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"rawfill command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


@core.bot.command(name="compfill")
async def compfill_cmd(ctx, *args: str):
    """
    !compfill [pair] [tf] [bars] [yes] - gives the STORED backtest records their confidence
    components (relative_strength / volume_profile ...), so `!components backtest` and the
    Components tab have rows to analyse. Without `yes` it only reports and writes nothing.

      !compfill                      every tracked pair x timeframe, 6000 bars
      !compfill ETH/USDT 4h 9000     one pair/timeframe, more history
      !compfill yes                  apply (a safety backup is taken first)

    How: replays the CURRENT logic over real history (like !compsim) and gives each stored
    backtest record the components of the simulated signal at the same bar. A record the
    current logic no longer produces stays empty. The components are what the current
    logic and settings score that bar with. Only `confidence_components` is written, only
    where missing; live records and everything adaptive TP/SL reads are never touched.
    """
    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    parsed = await _parse_fill_args(ctx, args, "compfill")
    if parsed is None:
        return
    apply, ticker, tf, num_bars = parsed
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)

    try:
        report = await _run_sim_job(
            ctx, "compfill", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "apply": apply},
            lambda progress: run_components_fill(exchange, scope_tickers, scope_tfs, num_bars, apply, progress=progress),
            intro=(f"⏳ {'Filling' if apply else 'Checking'} confidence components on stored backtest records: "
                   f"{len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars each."
                   f"{'' if apply else ' Nothing is written.'}"),
        )
        if report is None:
            return
        tot = report["totals"]
        lines = ["**🧩 Confidence components for backtest records**",
                 f"backtest records without them: **{tot['candidates']}** · "
                 f"{'filled' if report['applied'] else 'can be filled'}: **{tot['filled']}** · "
                 f"already had them: {tot['already']}",
                 f"skipped: no simulated signal at that bar {tot['unmatched']} (the current logic does not produce it, "
                 f"or it is outside the fetched bars) · entry does not match {tot['mismatch']}"]
        short = [c for c in report["bar_coverage"] if c["got"] < num_bars]
        if short:
            lines.append("⚠️ Bars requested vs received: " + ", ".join(f"{c['ticker']} {c['tf']} {c['got']}/{num_bars}" for c in short))
        for s_ in report["slots"]:
            if s_["candidates"]:
                lines.append(f"`{s_['ticker']} {s_['tf']}`: {s_['candidates']} to fill · {s_['filled']} ok · "
                             f"unmatched {s_['unmatched']} · mismatch {s_['mismatch']}")
        lines.append("")
        if report["applied"]:
            lines.append(f"✅ Written. Safety backup: `{report['backup_id']}`. Run `!components backtest` to see it.")
        elif tot["filled"]:
            lines.append(f"To write it: `!compfill{' ' + ticker if ticker else ''}{' ' + tf if tf else ''} {num_bars} yes` "
                         f"(only confidence_components is added, a safety backup is taken first).")
        else:
            lines.append("Nothing to fill.")
        if tot["unmatched"]:
            lines.append("Unmatched records older than the fetched bars can be reached with more `bars`; "
                         "the rest are signals the current logic would not give today.")
        await _send_long(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"compfill command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


@core.bot.command(name="mode")
async def mode_cmd(ctx, new_mode: str = ""):
    # 🆕 FIX BUG-LO001: don't use global MARKET_MODE directly.
    # Before: global MARKET_MODE — doesn't work correctly with
    # `from config import MARKET_MODE`.
    # Now: modify _cfg.MARKET_MODE, which every module reads from.
    if not new_mode:
        label = "🔵 Spot" if _cfg.MARKET_MODE == "spot" else "🟠 Futures"
        await ctx.send(f"Current mode: **{label}**\nTo switch: `!mode spot` or `!mode futures`")
        return

    new_mode = new_mode.lower()
    if new_mode not in ("spot", "futures"):
        await ctx.send("❌ Valid modes: `spot` or `futures`")
        return

    if new_mode == _cfg.MARKET_MODE:
        await ctx.send(f"⚠️ Already in **{_cfg.MARKET_MODE}** mode.")
        return

    # 🆕 FIX: same guard as the web API — switching mode resets every pair's
    # state, which used to make the bot silently forget an open position.
    if core.any_active_trades():
        await ctx.send("❌ Cannot switch market mode while a trade is open or a limit order is pending. Wait for it to close first.")
        return

    _cfg.MARKET_MODE = new_mode  # ← change via the module, not `global`

    save_mode(_cfg.MARKET_MODE)

    old_exchange = core._exchange_ref
    if _cfg.MARKET_MODE == "futures":
        exchange = ccxt.gate({"enableRateLimit": True, "options": {"defaultType": "swap"}})
    else:
        exchange = ccxt.gate({"enableRateLimit": True})
    core._exchange_ref = exchange
    if old_exchange is not None:  # don't leak the old HTTP session
        try:
            await asyncio.to_thread(old_exchange.close)
        except Exception as e:
            logger.warning(f"[MODE] Failed to close old exchange session: {e}")

    await core.reset_states_after_regime_change()

    label = "🔵 Spot (Gate.io Spot)" if _cfg.MARKET_MODE == "spot" else "🟠 Futures (Gate.io Perpetual)"
    await ctx.send(f"✅ Switched to **{label}**\n⚠️ Position states have been reset.")

@core.bot.command(name="utha")
async def utha_cmd(ctx, arg: str = ""):
    if not arg:
        status = "✅ ON" if _cfg.UT_HEIKIN_ASHI else "❌ OFF"
        await ctx.send(f"🕯️ Heikin Ashi for UT Bot: **{status}**\nTo change: `!utha on` or `!utha off`")
        return

    arg = arg.lower()
    if arg not in ("on", "off"):
        await ctx.send("❌ Valid values: `on` or `off`")
        return

    new_value = arg == "on"
    if new_value == _cfg.UT_HEIKIN_ASHI:
        status = "✅ already ON" if _cfg.UT_HEIKIN_ASHI else "❌ already OFF"
        await ctx.send(f"⚠️ Heikin Ashi for UT Bot is {status}.")
        return

    _cfg.UT_HEIKIN_ASHI = new_value
    _cfg.save_ut_ha(_cfg.UT_HEIKIN_ASHI)
    status = "✅ ENABLED" if _cfg.UT_HEIKIN_ASHI else "❌ DISABLED"
    await ctx.send(f"🕯️ Heikin Ashi for UT Bot **{status}**.")

@core.bot.command(name="htf")
async def htf_cmd(ctx, first: str = "", second: str = ""):
    """
    HTF bias. `!htf` shows it, `!htf 4h` sets the global HTF, `!htf 1h 4h` gives the 1h timeframe
    its own HTF (`!htf 1h default` removes it). A per-timeframe HTF must be longer than the timeframe
    (!htfsim measures which one pays off). Not while a trade is open on the affected timeframe(s).
    """
    valid_htfs = _cfg.HTF_VALID
    if not first:
        per_tf = ", ".join(f"{tf}→{h}" for tf, h in _cfg.HTF_BY_TF.items()) or "none"
        await ctx.send(f"🧬 Global HTF Bias: **{_cfg.HTF_BIAS.upper()}**\n"
                       f"Own HTF per timeframe: {per_tf}\n"
                       f"Available: {', '.join(f'`{h}`' for h in valid_htfs)}\n"
                       f"To change: `!htf 4h` (global) or `!htf 1h 4h` (one timeframe; `!htf 1h default` clears it)")
        return

    first = first.lower()

    if second:  # per-timeframe form: !htf <tf> <htf|default>
        tf, new_htf = first, second.lower()
        if tf not in TIMEFRAMES:
            await ctx.send(f"❌ `{first}` is not a tracked timeframe ({', '.join(TIMEFRAMES)}).")
            return
        clearing = new_htf in ("default", "global", "off", "none")
        if not clearing and not _cfg.htf_valid_for(tf, new_htf):
            await ctx.send(f"❌ HTF for {tf} must be one of {', '.join(valid_htfs)} and longer than {tf}.")
            return
        old = _cfg.htf_for(tf)
        target = _cfg.HTF_BIAS if clearing else new_htf
        if target == old and (clearing == (tf not in _cfg.HTF_BY_TF)):
            await ctx.send(f"⚠️ {tf} already uses HTF **{old.upper()}**.")
            return
        if core.any_active_trades(tf):
            await ctx.send(f"❌ Cannot change the HTF of {tf} while a trade is open on it. Wait for it to close first.")
            return
        if clearing:
            _cfg.HTF_BY_TF.pop(tf, None)
        else:
            _cfg.HTF_BY_TF[tf] = new_htf
        _cfg.save_htf_by_tf(_cfg.HTF_BY_TF)
        clear_htf_cache()
        await core.reset_states_after_regime_change([tf])
        await ctx.send(f"🧬 HTF of **{tf}**: **{old.upper()}** → **{_cfg.htf_for(tf).upper()}**"
                       f"{' (global)' if clearing else ''}\n⚠️ Position states of {tf} have been reset.")
        return

    new_htf = first
    if new_htf not in valid_htfs:
        await ctx.send(f"❌ Valid HTF values: {', '.join(valid_htfs)}")
        return

    if new_htf == _cfg.HTF_BIAS:
        await ctx.send(f"⚠️ HTF Bias is already **{_cfg.HTF_BIAS.upper()}**.")
        return

    # 🆕 FIX: same guard as the web API (see !mode).
    if core.any_active_trades():
        await ctx.send("❌ Cannot change the HTF timeframe while a trade is open or a limit order is pending. Wait for it to close first.")
        return

    old_htf = _cfg.HTF_BIAS
    _cfg.HTF_BIAS = new_htf
    _cfg.save_htf(_cfg.HTF_BIAS)
    clear_htf_cache()

    await core.reset_states_after_regime_change()

    await ctx.send(f"🧬 HTF Bias changed: **{old_htf.upper()}** → **{_cfg.HTF_BIAS.upper()}**\n"
                   f"⚠️ Position states have been reset.")

@core.bot.command(name="tpconfig")
async def tpconfig_cmd(ctx, param: str = "", value: str = ""):
    try:
        active_pct = _cfg.SAFE_TP_PERCENTILE if _cfg.USE_SAFE_TP else _cfg.TP_PERCENTILE
        active_mode = "SAFE 🛡️" if _cfg.USE_SAFE_TP else "AGGRESSIVE ⚡"

        if not param:
            await ctx.send(
                "**📚 Adaptive TP Configuration:**\n"
                f"• Active mode: **{active_mode}** | Percentile: **{active_pct*100:.0f}th**\n"
                f"• Aggressive percentile: **{_cfg.TP_PERCENTILE*100:.0f}th**\n"
                f"• Safe percentile: **{_cfg.SAFE_TP_PERCENTILE*100:.0f}th**\n"
                f"• History limit: **{_cfg.SIGNAL_HISTORY_LIMIT}** signals (stored per side: **{_cfg.history_keep()}**)\n"
                f"• Min TP: **{MIN_TP_PCT}%** | Max TP: **{MAX_TP_PCT}%**\n"
                f"• Max hold: **{_cfg.MAX_HOLD_BARS}** bars\n"
                "\nTo change: `!tpconfig mode safe` | `!tpconfig mode aggressive` | "
                "`!tpconfig limit 30` | `!tpconfig keep 150` | `!tpconfig percentile 70` | `!tpconfig safe 50`"
            )
            return

        param = param.lower()
        if param == "mode":
            if value.lower() == "safe":
                _cfg.USE_SAFE_TP = True
                save_tp_config()
                await ctx.send(f"🛡️ **Safe mode enabled** — TP now uses **{_cfg.SAFE_TP_PERCENTILE*100:.0f}th percentile**.")
            elif value.lower() in ("aggressive", "aggr"):
                _cfg.USE_SAFE_TP = False
                save_tp_config()
                await ctx.send(f"⚡ **Aggressive mode enabled** — TP now uses **{_cfg.TP_PERCENTILE*100:.0f}th percentile**.")
            else:
                await ctx.send("❌ Mode must be `safe` or `aggressive`")
        elif param == "limit":
            try:
                new_limit = int(value)
                if not (5 <= new_limit <= 200):
                    await ctx.send("❌ Limit must be between 5 and 200")
                    return
                old = _cfg.SIGNAL_HISTORY_LIMIT
                _cfg.SIGNAL_HISTORY_LIMIT = new_limit
                save_tp_config()
                await ctx.send(f"✅ History limit changed: **{old}** → **{new_limit}** signals")
            except ValueError:
                await ctx.send("❌ Invalid number")
        elif param == "keep":
            try:
                new_keep = int(value)
                if not (0 <= new_keep <= 2000):
                    await ctx.send("❌ Keep must be 0 (automatic) or up to 2000")
                    return
                old = _cfg.history_keep()
                _cfg.SIGNAL_HISTORY_KEEP = new_keep
                save_tp_config()
                await ctx.send(f"✅ Stored records per side: **{old}** → **{_cfg.history_keep()}** "
                               f"(the training window stays at {_cfg.SIGNAL_HISTORY_LIMIT})")
            except ValueError:
                await ctx.send("❌ Invalid number")
        elif param == "percentile":
            try:
                new_pct = float(value)
                if not (10 <= new_pct <= 99):
                    await ctx.send("❌ Percentile must be between 10 and 99")
                    return
                old = _cfg.TP_PERCENTILE
                _cfg.TP_PERCENTILE = new_pct / 100
                save_tp_config()
                await ctx.send(f"✅ Aggressive percentile changed: **{old*100:.0f}th** → **{new_pct:.0f}th**")
            except ValueError:
                await ctx.send("❌ Invalid number")
        elif param == "safe":
            try:
                new_pct = float(value)
                if not (10 <= new_pct <= 99):
                    await ctx.send("❌ Safe percentile must be between 10 and 99")
                    return
                old = _cfg.SAFE_TP_PERCENTILE
                _cfg.SAFE_TP_PERCENTILE = new_pct / 100
                save_tp_config()
                await ctx.send(f"✅ Safe percentile changed: **{old*100:.0f}th** → **{new_pct:.0f}th**")
            except ValueError:
                await ctx.send("❌ Invalid number")
        else:
            await ctx.send("❌ Unknown parameter. Use `mode`, `limit`, `keep`, `percentile`, or `safe`")
    except Exception as e:
        logger.error(f"TPConfig command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")

@core.bot.command(name="chop")
async def chop_cmd(ctx, tf: str = "", value: str = ""):
    try:
        if not tf:
            lines = ["**📊 CHOP Threshold Settings:**"]
            for t, v in CHOP_THRESHOLD.items():
                lines.append(f"• `{t}`: **{v}** (below = trend, above = sideways)")
            lines.append("\nTo change: `!chop 1h 55` or `!chop 4h 61.8`")
            msg = "\n".join(lines)
            while msg:
                chunk = msg[:1900]
                if len(msg) > 1900:
                    chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
                await ctx.send(chunk)
                msg = msg[len(chunk):].lstrip("\n")
            return

        tf = tf.lower()
        if tf not in TIMEFRAMES:
            await ctx.send(f"❌ Unknown timeframe. Available: {', '.join(f'`{t}`' for t in TIMEFRAMES)}")
            return

        if not value:
            current = CHOP_THRESHOLD.get(tf, 61.8)
            await ctx.send(f"📊 CHOP threshold for `{tf}`: **{current}**\nTo change: `!chop {tf} 55`")
            return

        try:
            new_val = float(value)
            if not (20.0 <= new_val <= 90.0):
                await ctx.send("❌ Value must be between 20 and 90")
                return
            old = CHOP_THRESHOLD.get(tf, 61.8)
            CHOP_THRESHOLD[tf] = new_val
            _cfg.save_chop(CHOP_THRESHOLD)
            await ctx.send(f"✅ CHOP threshold for `{tf}` changed: **{old}** → **{new_val}**")
        except ValueError:
            await ctx.send("❌ Invalid number")
    except Exception as e:
        logger.error(f"Chop command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")

def _history_closed_records(history: dict, ticker: str, tf: str) -> list:
    """Collects real (non-synthetic) closed records for a ticker/tf from
    signals_history.json, combining the long/short lists into one and
    sorting by signal timestamp (the only timestamp the file stores — it
    marks when the signal opened, not when it closed, but is a good enough
    proxy for chronological order since trades close in roughly the same
    order they open).

    🆕 FIX (architecture): !history used to read
    core.state[ticker][tf]["trade_history"] — a live, in-memory list that
    _reset_states_after_regime_change() (web_api.py: mode/htf/indicator
    parameter changes) wipes back to an empty list on every regime change,
    even when no trade is open at that moment. The web dashboard's History
    tab never had this problem because it reads signals_history.json
    instead, a separate on-disk log that regime-change resets never touch.
    Switching this command to the same source means Discord and the web
    dashboard always agree, and a config change can no longer make Discord
    "forget" real trade history.
    Synthetic records (from !sim, track="sim") are excluded — they are a
    what-if run against historical data, never a real executed trade."""
    slots = history.get(ticker, {}).get(tf, {})
    records = []
    for side in ("long", "short"):
        for rec in slots.get(side, []):
            # "unfilled" = legacy record from the removed limit-entry feature
            if rec.get("exit_type") in ("open", "unfilled") or rec.get("synthetic"):
                continue
            merged = dict(rec)
            merged["side"] = side
            records.append(merged)
    records.sort(key=lambda r: r.get("timestamp") or "")
    return records


def _history_format_line(i: int, rec: dict) -> str:
    """Formats one closed-trade line for !history. 'cancelled' (see
    reconcile_orphaned_signals in state.py) gets its own neutral marker —
    it isn't a win or a loss, it's an honest "we lost track of this one"."""
    exit_type = rec.get("exit_type", "?")
    pnl = rec.get("moved_pct", 0.0)
    if exit_type == "cancelled":
        emoji = "⚪"
    else:
        emoji = "🟢" if pnl > 0 else "🔴"
    result_label = "SL (post-TP1)" if exit_type == "sl_after_tp1" else exit_type.upper()
    track_label = rec.get("track", "a").upper()
    return f"{emoji} #{i} [{track_label}] {rec['side'].upper()} | PnL: {pnl:.2f}% | {result_label}"


@core.bot.command(name="history")
async def history_cmd(ctx, ticker: str = "", tf: str = ""):
    try:
        history = load_signals_history()
        lines = []

        if not ticker:
            lines = ["**📊 Trade History:**\n"]
            for t in history:
                for timeframe in history[t]:
                    records = _history_closed_records(history, t, timeframe)
                    if records:
                        lines.append(f"\n**`{t}` `{timeframe}` — {len(records)} trades:**")
                        for i, rec in enumerate(records[-5:], 1):
                            lines.append(_history_format_line(i, rec))

            if len(lines) == 1:
                await ctx.send("📭 No trade history yet.")
                return
        else:
            ticker = ticker.upper()
            if ticker not in history:
                await ctx.send(f"📭 No trade history for `{ticker}`")
                return
            if tf:
                tf = tf.lower()
                if tf not in history[ticker]:
                    await ctx.send(f"❌ No data for `{ticker}` `{tf}`")
                    return
                records = _history_closed_records(history, ticker, tf)
                if not records:
                    await ctx.send(f"📭 No trade history for `{ticker}` `{tf}`")
                    return
                lines = [f"**📊 `{ticker}` `{tf}` Trade History ({len(records)} trades):**\n"]
                for i, rec in enumerate(records[-10:], 1):
                    lines.append(_history_format_line(i, rec))
            else:
                lines = [f"**📊 `{ticker}` Trade History:**\n"]
                for timeframe in history[ticker]:
                    records = _history_closed_records(history, ticker, timeframe)
                    if records:
                        lines.append(f"\n**`{timeframe}` — {len(records)} trades:**")
                        for i, rec in enumerate(records[-5:], 1):
                            lines.append(_history_format_line(i, rec))

        msg = "\n".join(lines)
        # ✅ FIXED: split long messages into chunks
        while msg:
            chunk = msg[:1900]
            if len(msg) > 1900:
                chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
            await ctx.send(chunk)
            msg = msg[len(chunk):].lstrip("\n")
    except Exception as e:
        logger.error(f"History command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")

@core.bot.command(name="signals")
async def signals_cmd(ctx, ticker: str = "", tf: str = "", side: str = ""):
    try:
        history = load_signals_history()

        if not ticker:
            lines = ["**📚 Signal History Summary:**\n"]
            for t in history:
                for timeframe in history[t]:
                    for s in ("long", "short"):
                        records = [r for r in history[t][timeframe].get(s, []) if r["exit_type"] not in ("open", "unfilled")]
                        if records:
                            wins = sum(1 for r in records if r["moved_pct"] > 0)
                            avg_mfe = np.mean([r["max_favorable_pct"] for r in records])
                            lines.append(f"• `{t}` `{timeframe}` {s.upper()}: {len(records)} signals | Wins: {wins}/{len(records)} | Avg MFE: {avg_mfe:.2f}%")
            if len(lines) == 1:
                await ctx.send("📭 No signal history yet.")
                return
            msg = "\n".join(lines)
            while msg:
                chunk = msg[:1900]
                if len(msg) > 1900:
                    chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
                await ctx.send(chunk)
                msg = msg[len(chunk):].lstrip("\n")
            return

        ticker = ticker.upper()
        if ticker not in history:
            await ctx.send(f"📭 No history for `{ticker}`")
            return

        if not tf:
            lines = [f"**📚 `{ticker}` Signal History:**\n"]
            for timeframe in history[ticker]:
                for s in ("long", "short"):
                    records = [r for r in history[ticker][timeframe].get(s, []) if r["exit_type"] not in ("open", "unfilled")]
                    if records:
                        wins = sum(1 for r in records if r["moved_pct"] > 0)
                        avg_mfe = np.mean([r["max_favorable_pct"] for r in records])
                        lines.append(f"• `{timeframe}` {s.upper()}: {len(records)} signals | Wins: {wins}/{len(records)} | Avg MFE: {avg_mfe:.2f}%")
            msg = "\n".join(lines)
            while msg:
                chunk = msg[:1900]
                if len(msg) > 1900:
                    chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
                await ctx.send(chunk)
                msg = msg[len(chunk):].lstrip("\n")
            return

        tf = tf.lower()
        if tf not in history[ticker]:
            await ctx.send(f"📭 No history for `{ticker}` `{tf}`")
            return

        if not side:
            lines = [f"**📚 `{ticker}` `{tf}` Signal History:**\n"]
            for s in ("long", "short"):
                records = [r for r in history[ticker][tf].get(s, []) if r["exit_type"] not in ("open", "unfilled")]
                if records:
                    wins = sum(1 for r in records if r["moved_pct"] > 0)
                    avg_mfe = np.mean([r["max_favorable_pct"] for r in records])
                    lines.append(f"• {s.upper()}: {len(records)} signals | Wins: {wins}/{len(records)} | Avg MFE: {avg_mfe:.2f}%")
            msg = "\n".join(lines)
            while msg:
                chunk = msg[:1900]
                if len(msg) > 1900:
                    chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
                await ctx.send(chunk)
                msg = msg[len(chunk):].lstrip("\n")
            return

        side = side.lower()
        if side not in ("long", "short"):
            await ctx.send("❌ Side must be `long` or `short`")
            return

        records = [r for r in history[ticker][tf].get(side, []) if r["exit_type"] not in ("open", "unfilled")]
        if not records:
            await ctx.send(f"📭 No {side} history for `{ticker}` `{tf}`")
            return

        lines = [f"**📚 `{ticker}` `{tf}` {side.upper()} Signal History ({len(records)} signals):**\n"]
        for i, rec in enumerate(records[-15:], 1):
            emoji = "🟢" if rec["moved_pct"] > 0 else "🔴"
            result_label = "SL (post-TP1)" if rec["exit_type"] == "sl_after_tp1" else rec["exit_type"].upper()
            lines.append(
                f"{emoji} #{i} Entry: ${rec['entry']} → Exit: ${rec['exit']} | "
                f"MFE: {rec['max_favorable_pct']:.2f}% | MAE: {rec['max_adverse_pct']:.2f}% | "
                f"Result: {result_label}"
            )
        msg = "\n".join(lines)
        while msg:
            chunk = msg[:1900]
            if len(msg) > 1900:
                chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
            await ctx.send(chunk)
            msg = msg[len(chunk):].lstrip("\n")
    except Exception as e:
        logger.error(f"Signals command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")

@core.bot.command(name="components", aliases=["confcomp"])
async def components_cmd(ctx, *args):
    """
    Usage: !components [min_samples] [split] [shadow]   (any order, all optional)
      split  — also bucket by track and regime (like !compsim does).
      shadow — add rows for entries an Entry switch (web Settings) blocked,
               replayed on the bars that followed (shadow.py); marked
               `shadow`, never pooled with real trades.

    🆕 (external review): reports whether the relative_strength /
    volume_profile confidence components (see calc_confidence() in
    signals.py) actually correlate with trade outcomes, bucketed by
    (side, component value) — long/short kept separate since these are
    direction-dependent bonuses/penalties; pooling them could hide a real
    effect that flips sign with direction, or fabricate one that isn't
    there.

    Same logic as the standalone analyze_component_correlation.py script,
    ported here as a Discord command so it can be run against the live
    signals_history.json without shell/exec access to the container (e.g.
    a TrueNAS custom-app deployment).

    win_rate / avg_mfe are both truncated by whatever TP policy closed
    each trade (see update_raw_outcome()'s docstring in state.py) —
    avg_mfe (from raw_mfe_pct) is the metric closest to a policy-free
    read of what the market actually did, and the one worth trusting once
    it has enough samples of its own; win_rate/avg_mfe (the older fields)
    are only a first look.
    """
    try:
        min_samples = 30
        opts = set()
        bad = []
        for a in args:
            a = str(a).lower()
            if a.isdigit():
                min_samples = int(a)
            elif a in ("split", "shadow", "pair", "live", "backtest"):
                opts.add(a)
            else:
                bad.append(a)
        if bad:
            await ctx.send(f"❌ Unknown option(s): {', '.join(bad)}. Usage: `!components [min_samples] [split] [pair] [shadow] [live|backtest]`")
            return
        if {"live", "backtest"} <= opts:
            await ctx.send("❌ Choose either `live` or `backtest`, not both (neither = all records).")
            return
        want_split = "split" in opts
        want_shadow = "shadow" in opts
        want_pair = "pair" in opts
        origin = "live" if "live" in opts else ("backtest" if "backtest" in opts else "all")

        report = analyze_confidence_components(
            min_samples=min_samples,
            group_by=(["track", "regime"] if want_split else []) + (["ticker"] if want_pair else []) or None,
            include_shadow=want_shadow,
            origin=origin,
        )

        header = f"**🧪 Confidence component analysis** ({report['total_closed']} closed {origin if origin != 'all' else ''} records total"
        if want_shadow:
            header += f", {report.get('shadow_closed', 0)} closed shadow"
        lines = [header + ")\n"]
        if not report.get("components_in_score", True):
            lines.append("ℹ️ relative_strength / volume_profile no longer add to the displayed confidence score (no effect that held up) — still calculated and stored, so this analysis keeps working.\n")

        for comp_name in ("relative_strength", "volume_profile"):
            rows = report["components"][comp_name]
            lines.append(f"**{comp_name}:**")
            if not rows:
                lines.append("  no closed records carry this component yet.\n")
                continue
            for row in rows:
                raw_str = f", raw_mfe={row['avg_raw_mfe']:.2f}% (n={row['raw_mfe_n']})" if row["avg_raw_mfe"] is not None else ", raw_mfe=n/a"
                flag = "" if row["enough_samples"] else f" ⚠️ only {row['n']}/{min_samples}"
                exit_str = " ".join(f"{et}={c}" for et, c in sorted(row["exit_counts"].items()))
                slice_str = f" {row['ticker']}" if "ticker" in row else ""
                if "track" in row or "regime" in row:
                    slice_str += f" track={row.get('track', '?')} regime={row.get('regime', '?')}"
                if row.get("src") == "shadow":
                    slice_str += " 👻shadow"
                lines.append(
                    f"  `{row['side']}` value={row['value']:>3}{slice_str}: n={row['n']} win_rate={row['win_rate']:.0%} "
                    f"avg_mfe={row['avg_mfe']:.2f}%{raw_str}  [{exit_str}]{flag}"
                )
            lines.append("")

        lines.append(f"Rule of thumb: trust a row once n >= {min_samples} AND raw_mfe's own n is close to it — avg_mfe alone is a first look, raw_mfe is the real read.")

        msg = "\n".join(lines)
        while msg:
            chunk = msg[:1900]
            if len(msg) > 1900:
                chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
            await ctx.send(chunk)
            msg = msg[len(chunk):].lstrip("\n")
    except Exception as e:
        logger.error(f"Components command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


@core.bot.command(name="structcheck", aliases=["structconfirm"])
async def structcheck_cmd(ctx, *args):
    """!structcheck [long|short] [live|backtest] [trend]

    Read-only: would an entry filter "only trades whose market structure confirms the side"
    have paid, in NET PnL (moved_pct minus the assumed fee), not raw_mfe? For each rule
    (vp+5, rs>=0, rs+5, vp+5 or rs+5, vp+5 and rs+5) it compares the trades the rule would
    keep with the ones it would reject: n, total, average, win rate, a bootstrap 95%
    interval of the difference, the same split into an older and a newer half of the
    history, and per pair. A rule is called "supported" only when the interval is above 0,
    both halves agree and most pairs agree. Needs confidence_components on the records
    (`!compfill` fills the backtest ones). Changes nothing."""
    import structure_study
    try:
        opts = [str(a).lower() for a in args]
        bad = [a for a in opts if a not in ("long", "short", "live", "backtest", "trend")]
        if bad:
            await ctx.send(f"❌ Unknown option(s): {', '.join(bad)}. Usage: `!structcheck [long|short] [live|backtest] [trend]`")
            return
        side = "short" if "short" in opts else "long"
        origin = "live" if "live" in opts else ("backtest" if "backtest" in opts else "all")
        regime = "TREND" if "trend" in opts else None
        rep = await asyncio.to_thread(structure_study.analyze_structure_confirm, None, side, origin, regime)
        lines = [f"**🧭 Structure confirm check** — {side}s, {origin} records, regime {rep['regime']}, fee {rep['fee_pct']}%/trade",
                 f"{rep['n']} closed trades with components (skipped: {rep['skipped']['cancelled']} cancelled, "
                 f"{rep['skipped']['no_components']} without components). Baseline: n={rep['baseline']['n']} "
                 f"total={rep['baseline']['total']}% avg={rep['baseline']['avg']}%", ""]
        icon = {"supported": "✅", "mixed": "🟡", "not_supported": "❌", "too_few": "⚠️"}
        for r in rep["rules"]:
            k, j = r["kept"], r["rejected"]
            ci = f"[{r['ci95'][0]:+.2f}, {r['ci95'][1]:+.2f}]" if r["ci95"] else "n/a"
            halves = " / ".join(f"{h['half']} {h['diff']:+.2f}" if h["diff"] is not None else f"{h['half']} n/a" for h in r["halves"])
            lines.append(f"{icon[r['verdict']]} `{r['rule']}` ({r['verdict']}) keeps {r['kept_share']:.0%}: "
                         f"kept n={k['n']} avg={k['avg']} total={k['total']} | rejected n={j['n']} avg={j['avg']}")
            lines.append(f"   diff avg {r['diff_avg']} CI95 {ci} · halves {halves} · pairs positive {r['pairs_pos']}/{r['pairs_n']}")
        lines += ["", "Trades of different pairs share one market phase and A/U trades often share a bar, so the intervals are optimistic. "
                      "Only a rule marked supported is worth turning into a filter."]
        msg = "\n".join(lines)
        while msg:
            chunk = msg[:1900]
            if len(msg) > 1900:
                chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
            await ctx.send(chunk)
            msg = msg[len(chunk):].lstrip("\n")
    except Exception as e:
        logger.error(f"structcheck command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")

async def _run_sim_job(ctx, kind: str, params: dict, run, intro: str):
    """Starts a background simulation job (sim_jobs.py - shared with the web
    dashboard, one at a time) and waits for it, posting a short progress line
    about every 90 s so a multi-minute run isn't silent. Returns the job's
    result, or None when it could not start / failed (already reported)."""
    try:
        job = sim_jobs.jobs.start(kind, params, run)
    except sim_jobs.SimBusy as busy:
        await ctx.send(
            f"⏳ A {busy.job.kind} simulation is already running "
            f"({busy.job.done}/{busy.job.total} backtests done) — wait for it to finish."
        )
        return None

    await ctx.send(intro)
    while True:
        finished, _ = await asyncio.wait({job.task}, timeout=90)
        if finished:
            break
        try:
            await ctx.send(f"⏳ …{job.done}/{job.total} backtests done ({job.message})")
        except Exception as e:
            logger.warning(f"[SIM] progress message failed: {e}")

    if job.status == "done":
        return job.result
    await ctx.send(f"❌ Simulation {job.status}: {job.error}")
    return None


@core.bot.command(name="tp1sim", aliases=["tp1compare"])
async def tp1sim_cmd(ctx, ticker: str = "", tf: str = "", num_bars: int = 3000):
    """
    🆕 (external review, TP1-mode comparison): dry-run backtest_history()
    once per TP1_SL_MODE_FRACTIONS value (breakeven/quarter_tp1/half_tp1/
    three_quarter_tp1) on real historical OHLCV — reusing the exact same
    simulation the live bot's own backtest already runs, not a separate
    bespoke replay — and reports win rate / avg PnL per mode, split by
    track and regime (the breakdown the original analysis specifically
    wanted). Every run uses dry_run=True: nothing is written to
    signals_history.json and the live TP1_SL_MODE setting is never
    touched, so this is safe to run repeatedly without corrupting
    production history or affecting the currently deployed mode.

    Usage: !tp1sim [ticker] [tf] [num_bars]
      no args        — every tracked pair × timeframe, 3000 bars each
      !tp1sim BTC/USDT 4h        — just that pair/timeframe
      !tp1sim BTC/USDT 4h 1500   — fewer bars, faster

    🆕 Asymmetric-dropout fix: backtest_history()'s inner horizon
    (idx + MAX_HOLD_BARS) is measured from ENTRY, not from the TP1-hit
    bar. A LOOSER post-TP1 SL (breakeven) needs a bigger adverse move to
    resolve than a TIGHTER one (three_quarter_tp1), so it's systematically
    more likely to run out of bars before resolving — over the exact same
    historical window, breakeven can end up with FEWER counted trades than
    three_quarter_tp1 purely from this timeout effect, not because TP1 was
    reached less often. backtest_history() now persists tp1_reached so
    those timed-out trades can be recovered here instead of silently
    vanishing from one mode's sample and not another's — each row below
    reports n_timeout separately, included in avg_pnl (their moved_pct at
    the force-close price is real) but not counted as a win in win_rate
    (their outcome past that point is genuinely unknown).

    This is a slow, CPU-heavy command (num_pairs × num_timeframes × 4
    full backtests) — expect it to take a while on the default scope.

    🆕 Scope note: n is summed across whatever pair(s)/timeframe(s) this
    particular call covers — a narrower scope (e.g. one pair/tf) will
    naturally show a smaller n than a broader one, even with more bars
    per pair. Compare runs with the SAME ticker/tf scope to isolate the
    effect of num_bars; comparing e.g. one broad 3000-bar run against one
    narrow 6000-bar run conflates "more history" with "fewer pairs".
    """
    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return

    num_bars = _clamp_bars(num_bars)
    scope_tickers = [ticker.upper()] if ticker else list(TICKERS)
    scope_tfs = [tf.lower()] if tf else list(TIMEFRAMES)
    for t in scope_tickers:
        if t not in TICKERS:
            await ctx.send(f"❌ `{t}` is not a tracked pair.")
            return
    for f in scope_tfs:
        if f not in TIMEFRAMES:
            await ctx.send(f"❌ `{f}` is not a tracked timeframe.")
            return

    try:
        result = await _run_sim_job(
            ctx, "tp1sim", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars},
            lambda progress: run_tp1_mode_comparison(exchange, scope_tickers, scope_tfs, num_bars, progress=progress),
            intro=(
                f"⏳ Running TP1-mode comparison: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s) × 4 modes, "
                f"{num_bars} bars each. This is slow — sit tight."
            ),
        )
        if result is None:
            return

        lines = [f"**🧪 TP1-mode comparison** (dry-run backtest, {num_bars} bars requested — nothing written to history)\n"]

        # 🆕 (external review, real-run follow-up): more bars than one
        # request can return get paginated (_fetch_ohlcv_paginated()) — but
        # even so, num_bars can still come back short if that much history
        # genuinely doesn't exist for this pair/timeframe. Surfacing it
        # here directly, once per pair/tf, instead of leaving it to server
        # logs, so a short count isn't mistaken for a bug when it's just
        # limited listing history.
        short_pairs = [c for c in result["bar_coverage"] if c["got"] < c["requested"]]
        if short_pairs:
            lines.append("⚠️ Bars requested vs. actually received (may reflect real available history, not necessarily a fetch problem):")
            for c in short_pairs:
                lines.append(f"  {c['ticker']} {c['tf']}: requested {c['requested']}, got {c['got']}")
            lines.append("")

        for mode_name, rows in result["modes"].items():
            lines.append(f"**{mode_name}:**")
            if not rows:
                lines.append("  no TP1-hit trades in this sample.\n")
                continue
            for row in rows:
                flag = "" if row["n"] >= 5 else " ⚠️ tiny sample"
                timeout_str = f" (incl. {row['n_timeout']} timed-out)" if row["n_timeout"] else ""
                lines.append(
                    f"  track={row['track']} regime={row['regime']}: n={row['n']}{timeout_str} "
                    f"win_rate={row['win_rate']:.0%} avg_pnl={row['avg_pnl']:+.2f}%{flag}"
                )
            lines.append("")

        lines.append(
            "n_timeout = reached TP1 but neither TP2 nor the moved SL resolved within MAX_HOLD_BARS of entry — "
            "counted in avg_pnl (real force-close PnL), not counted as a win. Compare n_timeout across modes for "
            "the same track/regime before trusting a win_rate difference — a big gap there means the comparison "
            "itself is lopsided, not just the underlying trades."
        )

        msg = "\n".join(lines)
        while msg:
            chunk = msg[:1900]
            if len(msg) > 1900:
                chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
            await ctx.send(chunk)
            msg = msg[len(chunk):].lstrip("\n")
    except Exception as e:
        logger.error(f"tp1sim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")

@core.bot.command(name="compsim", aliases=["compcompare"])
async def compsim_cmd(ctx, ticker: str = "", tf: str = "", num_bars: int = 3000, min_samples: int = 30):
    """
    🆕 (external review, component-backtest): dry-run backtest_history()
    with compute_confidence=True on real historical OHLCV — reconstructs
    relative_strength/volume_profile confidence components point-in-time
    at each simulated entry, the same way calc_confidence() scores them
    live (via the shared _rs_vp_components()) — then feeds the result
    through the same analyze_confidence_components() the live !components
    command uses, so the report format and thresholds are identical.

    The point: !components only has as many samples as the live bot has
    actually closed since confidence_components was added — could be
    weeks away from a trustworthy n. This replays real market history
    instead of waiting for it to happen again live.

    Usage: !compsim [ticker] [tf] [num_bars] [min_samples]
      no args        — every tracked pair × timeframe, 3000 bars each
      !compsim ETH/USDT 4h 6000       — just that pair/timeframe, more history
      !compsim ETH/USDT 4h 6000 50    — stricter sample threshold

    dry_run=True throughout: nothing is written to signals_history.json.

    Caveat: onchain_bias has no historical equivalent (see
    backtest_history()'s compute_confidence docstring) — it's simply
    absent from these records, not zero. regime/track/htf/frama/
    signal_confluence ARE all reconstructed point-in-time, same inputs
    live's calc_confidence() would have seen.

    This is a slow, CPU-heavy command (num_pairs × num_timeframes full
    backtests, each also fetching BTC as the relative-strength benchmark)
    — expect it to take a while on the default scope.
    """
    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return

    num_bars = _clamp_bars(num_bars)
    scope_tickers = [ticker.upper()] if ticker else list(TICKERS)
    scope_tfs = [tf.lower()] if tf else list(TIMEFRAMES)
    for t in scope_tickers:
        if t not in TICKERS:
            await ctx.send(f"❌ `{t}` is not a tracked pair.")
            return
    for f in scope_tfs:
        if f not in TIMEFRAMES:
            await ctx.send(f"❌ `{f}` is not a tracked timeframe.")
            return

    min_samples = max(1, min(10000, min_samples))
    try:
        report = await _run_sim_job(
            ctx, "compsim", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "min_samples": min_samples},
            lambda progress: run_component_backtest(exchange, scope_tickers, scope_tfs, num_bars, min_samples, progress=progress),
            intro=(
                f"⏳ Running component backtest: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), "
                f"{num_bars} bars each (+ BTC benchmark fetch per pair). This is slow — sit tight."
            ),
        )
        if report is None:
            return

        lines = [f"**🧪 Component backtest** ({report['total_closed']} closed records simulated, {num_bars} bars requested per pair/tf)\n"]

        short_pairs = [c for c in report["bar_coverage"] if c["got"] < num_bars]
        if short_pairs:
            lines.append("⚠️ Bars requested vs. actually received (may reflect real available history):")
            for c in short_pairs:
                lines.append(f"  {c['ticker']} {c['tf']}: requested {num_bars}, got {c['got']}")
            lines.append("")

        for comp_name in ("relative_strength", "volume_profile"):
            rows = report["components"][comp_name]
            lines.append(f"**{comp_name}:**")
            if not rows:
                lines.append("  no records carry this component.\n")
                continue
            for row in rows:
                raw_str = f", raw_mfe={row['avg_raw_mfe']:.2f}% (n={row['raw_mfe_n']})" if row["avg_raw_mfe"] is not None else ", raw_mfe=n/a"
                flag = "" if row["enough_samples"] else f" ⚠️ only {row['n']}/{min_samples}"
                exit_str = " ".join(f"{et}={c}" for et, c in sorted(row["exit_counts"].items()))
                # 🆕 (external review, component-backtest follow-up): now
                # broken down by track/regime (run_component_backtest()
                # defaults to group_by=["track","regime"]) — pooling A/U
                # and TREND/NORMAL together risked hiding a real effect or
                # manufacturing one that's really two cancelling out.
                slice_str = f"track={row.get('track', '?')} regime={row.get('regime', '?')}"
                lines.append(
                    f"  `{row['side']}` value={row['value']:>3} {slice_str}: n={row['n']} win_rate={row['win_rate']:.0%} "
                    f"avg_mfe={row['avg_mfe']:.2f}%{raw_str}  [{exit_str}]{flag}"
                )

            lines.append("")

        lines.append(
            f"Same report shape as !components. raw_mfe here is computed from the bars after each simulated entry "
            f"(the whole MAX_HOLD_BARS window, whatever TP/SL closed the trade — the same horizon live "
            f"update_raw_outcome() covers). Rule of thumb: trust a row once n >= {min_samples}."
        )

        msg = "\n".join(lines)
        while msg:
            chunk = msg[:1900]
            if len(msg) > 1900:
                chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
            await ctx.send(chunk)
            msg = msg[len(chunk):].lstrip("\n")
    except Exception as e:
        logger.error(f"compsim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


def _fmt_funnel_cell(key: str, cell: dict) -> list:
    """Two report lines for one track/side funnel cell (shared by !filtersim
    and !filterstats). Only filters that rejected something are listed."""
    trig, passed = cell["triggers"], cell["passed"]
    if not trig:
        return [f"`{key}`: no triggers"]
    blocked = sorted(((n, k) for k, n in cell["blocked_by"].items() if n), reverse=True)
    sole = sorted(((n, k) for k, n in cell["sole"].items() if n), reverse=True)
    out = [f"`{key}`: {trig} triggers → {passed} passed ({passed / trig:.0%})"]
    if blocked:
        out.append("   rejected by: " + ", ".join(f"{k} {n}" for n, k in blocked))
    if sole:
        out.append("   ONLY this filter: " + ", ".join(f"{k} {n}" for n, k in sole))
    return out


@core.bot.command(name="filtersim", aliases=["filterablation"])
async def filtersim_cmd(ctx, ticker: str = "", tf: str = "", num_bars: int = 3000):
    """
    Filter ablation: dry-run backtest_history() once per variant on real
    historical OHLCV - the live filter setup (baseline), each filter flipped one
    at a time (-x = off, +x = on if it is currently off), the "trend cluster"
    (frama+slope+chop+htf) off together, and everything off. Reports trades,
    win rate and PnL per variant plus a funnel for the baseline (how many raw
    A/U triggers each filter rejected, and how many ONLY that filter rejected).
    Nothing is written to signals_history.json and no setting is touched.

    Usage: !filtersim [ticker] [tf] [num_bars]
      no args                    - every tracked pair x timeframe, 3000 bars
      !filtersim ETH/USDT 4h 6000 - just that pair/timeframe, more history

    Slow and CPU-heavy (pairs x timeframes x ~11 variants backtests). Spread is
    live order-book only and cannot be backtested. Live entry switches are not applied.
    """
    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return

    num_bars = _clamp_bars(num_bars)
    scope_tickers = [ticker.upper()] if ticker else list(TICKERS)
    scope_tfs = [tf.lower()] if tf else list(TIMEFRAMES)
    for t in scope_tickers:
        if t not in TICKERS:
            await ctx.send(f"❌ `{t}` is not a tracked pair.")
            return
    for f in scope_tfs:
        if f not in TIMEFRAMES:
            await ctx.send(f"❌ `{f}` is not a tracked timeframe.")
            return

    try:
        result = await _run_sim_job(
            ctx, "filtersim", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars},
            lambda progress: run_filter_ablation(exchange, scope_tickers, scope_tfs, num_bars, progress=progress),
            intro=(
                f"⏳ Running filter ablation: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s) × "
                f"~11 variants, {num_bars} bars each. This is slow — sit tight."
            ),
        )
        if result is None:
            return

        on = [k for k in FILTER_KEYS if result["base_flags"][k]]
        off = [k for k in FILTER_KEYS if not result["base_flags"][k]]
        lines = [f"**🧪 Filter ablation** (dry-run, {num_bars} bars requested per pair/tf — nothing written)\n",
                 f"Live filters ON: {', '.join(on) or 'none'} | OFF: {', '.join(off) or 'none'}\n"]

        short_pairs = [c for c in result["bar_coverage"] if c["got"] < c["requested"]]
        if short_pairs:
            lines.append("⚠️ Bars requested vs. actually received (may reflect real available history):")
            for c in short_pairs:
                lines.append(f"  {c['ticker']} {c['tf']}: requested {c['requested']}, got {c['got']}")
            lines.append("")

        lines.append("**Funnel (baseline) — raw trigger → passed all filters**")
        for key in ("a_long", "a_short", "u_long", "u_short"):
            cell = result["funnel"].get(key)
            lines.extend(_fmt_funnel_cell(key, cell) if cell else [f"`{key}`: no triggers"])
        lines.append("")

        base_total = next((v["total"] for v in result["variants"] if v["name"] == "baseline"), None)
        lines.append("**Variants** (n trades, win rate incl. partial wins, avg PnL ± se, total PnL; Δ vs baseline)")
        for v in result["variants"]:
            tot = v["total"]
            if not tot["n"]:
                lines.append(f"`{v['name']}`: no trades")
                continue
            se_str = f"±{tot['se']:.2f}" if tot["se"] is not None else ""
            flag = " ⚠️ tiny sample" if tot["n"] < 30 else ""
            delta_str = ""
            hint = ""
            d = v.get("delta")
            if d:
                delta_str = f" | Δn {d['n']:+d}, Δavg {d['avg_pnl']:+.2f}%, Δtotal {d['total_pnl']:+.1f}%"
                if (base_total and base_total["se"] is not None and d["n"] >= 5
                        and d["avg_pnl"] >= -base_total["se"] and not v["name"].startswith("+")):
                    hint = " 💡 no clear cost to dropping it"
            lines.append(
                f"`{v['name']}`: n={tot['n']} win={tot['win_rate']:.0%} avg={tot['avg_pnl']:+.2f}%{se_str} "
                f"total={tot['total_pnl']:+.1f}%{delta_str}{flag}{hint}"
            )

        lines.append(
            "\nNumbers are unlevered % moves of the simulated trades. A Δavg inside ~2×se is noise — "
            "compare Δn and Δtotal together, and prefer a bigger `bars`/scope before acting on small samples. "
            "TP/SL calibration is identical for every variant (live history), so the comparison is like-for-like."
        )
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"filtersim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


def _fmt_smc_event(ev: dict) -> str:
    """One report line for one SMC event (see smc.analyze_smc()). Δ is the average
    directional return minus the unconditional average for the same direction and
    horizon; w is the win rate of the 1-ATR race (its difference vs baseline, in
    percentage points, in brackets)."""
    parts = []
    flag = ""
    for h in ev["horizons"]:
        if h["n"] == 0 or h["d_ret"] is None:
            parts.append(f"{h['h']}b —")
            continue
        wr = f"{h['win_rate']:.0%}" if h["win_rate"] is not None else "—"
        dw = f"({h['d_win'] * 100:+.0f})" if h["d_win"] is not None else ""
        parts.append(f"{h['h']}b Δ{h['d_ret']:+.2f}% w{wr}{dw}")
        if h["n"] >= 30 and h["z_ret"] is not None and h["z_win"] is not None:
            if h["z_ret"] >= 3 and h["z_win"] >= 2:
                flag = " 💡"
            elif h["z_ret"] <= -3 and h["z_win"] <= -2 and flag != " 💡":
                flag = " 🔻"
    tiny = " ⚠️" if ev["count"] < 30 else ""
    side = "long" if ev["direction"] > 0 else "short"
    return f"`{ev['name']}` ({side}) n={ev['count']}{tiny} | " + " | ".join(parts) + flag


@core.bot.command(name="smcsim", aliases=["smcstudy"])
async def smcsim_cmd(ctx, ticker: str = "", tf: str = "", num_bars: int = 6000):
    """
    Smart Money Concepts event study (research only - nothing here trades, filters
    or touches a setting, and nothing is written to signals_history.json).

    Detects liquidity sweeps, break of structure (BOS), change of character (CHoCH),
    fair value gaps (FVG) and "sweep then market-structure shift" on every closed
    candle of real history, then asks: after such an event, does price do better
    than after an arbitrary bar? Entry = next bar's open, held 6/12/24 bars;
    measured by directional return and a 1-ATR race (+1 ATR vs -1 ATR first).

    Usage: !smcsim [ticker] [tf] [num_bars]
      no args                      - every tracked pair x timeframe, 6000 bars
      !smcsim ETH/USDT 4h 8000     - just that pair/timeframe, more history

    Fast (no backtest, just candles). Parameters are fixed on purpose - see smc.py.
    """
    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return

    num_bars = _clamp_bars(num_bars)
    scope_tickers = [ticker.upper()] if ticker else list(TICKERS)
    scope_tfs = [tf.lower()] if tf else list(TIMEFRAMES)
    for t in scope_tickers:
        if t not in TICKERS:
            await ctx.send(f"❌ `{t}` is not a tracked pair.")
            return
    for f in scope_tfs:
        if f not in TIMEFRAMES:
            await ctx.send(f"❌ `{f}` is not a tracked timeframe.")
            return

    try:
        result = await _run_sim_job(
            ctx, "smcsim", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars},
            lambda progress: smc.run_smc_study(exchange, scope_tickers, scope_tfs, num_bars, progress=progress),
            intro=f"⏳ Running the SMC event study: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars each.",
        )
        if result is None:
            return

        p = result["params"]
        lines = [f"**🧠 SMC event study** (research only, {num_bars} bars requested — nothing written, nothing trades)\n",
                 f"Fixed params: swing {p['swing_n']}/{p['swing_n']} bars, sweep→shift window {p['mss_window']} bars, "
                 f"FVG ≥ {p['fvg_min_atr']} ATR, entry = {p['entry']}, race = ±{p['race_atr']:g} ATR, "
                 f"same event closer than {p['event_cooldown']} bars is dropped.\n"]

        short_pairs = [c for c in result["bar_coverage"] if c["got"] < c["requested"]]
        if short_pairs:
            lines.append("⚠️ Bars requested vs. actually received (may reflect real available history):")
            for c in short_pairs:
                lines.append(f"  {c['ticker']} {c['tf']}: requested {c['requested']}, got {c['got']}")
            lines.append("")
        for s in result["skipped"]:
            lines.append(f"⚠️ {s['ticker']} {s['tf']} skipped: {s['reason']}")

        for r in result["results"]:
            lines.append(f"\n**{r['ticker']} {r['tf']}** — {r['bars']} closed bars")
            for key in ("long", "short"):
                base = " | ".join(
                    f"{b['h']}b {b['avg_ret']:+.2f}% w{b['win_rate']:.0%}"
                    for b in r["baseline"][key] if b["avg_ret"] is not None and b["win_rate"] is not None
                )
                lines.append(f"baseline {key} (every bar): {base}")
            for ev in r["events"]:
                lines.append(_fmt_smc_event(ev))

        lines.append(
            "\nΔ = average directional return after the event minus the average for ANY bar in the same direction and "
            "horizon (so a rising market doesn't count as an edge). w = win rate of the ±1 ATR race, in brackets the "
            "difference vs baseline in points. 💡 = Δ at least 3 se AND win rate at least 2 z above baseline (n ≥ 30); "
            "🔻 = the opposite, i.e. the event is a bad time to enter that way. "
            "Roughly 170 numbers are tested per full run, so a lone 💡 can be luck - look for the SAME event holding on "
            "both pairs and both timeframes. Events within 24 bars of each other share price moves, so the real sample "
            "is smaller than n."
        )
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"smcsim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


def _fmt_filter_set(flags: dict) -> str:
    """`all on` / `off: chop, slope` - compact view of one filter set."""
    off = [k for k in FILTER_KEYS if not flags.get(k)]
    return "all on" if not off else "off: " + ", ".join(off)


def _fmt_autotune_stats(label: str, st: dict) -> str:
    return f"{label} n={st['n']} avg={st['avg']:+.2f}% total={st['total']:+.1f}%"


def _autotune_lines(result: dict, applied: bool) -> list:
    lines = []
    for ticker, per_tf in result["results"].items():
        for tf, r in per_tf.items():
            if r["changed"]:
                head = "✅ " + ("pinned" if applied else "would pin")
                bs, cs = r["best_stats"], r["current_stats"]
                lines.append(f"**{ticker} {tf}** {head}: {_fmt_filter_set(r['chosen'])}  (was {_fmt_filter_set(r['current'])})")
                lines.append(f"   {_fmt_autotune_stats('now ', bs['all'])} | {_fmt_autotune_stats('was ', cs['all'])}")
                if r["validated"]:
                    lines.append(f"   out-of-sample: {_fmt_autotune_stats('now ', bs['test'])} | {_fmt_autotune_stats('was ', cs['test'])}")
                lines.extend(_autotune_check_lines(r.get("checks")))
            else:
                lines.append(f"**{ticker} {tf}** unchanged ({_fmt_filter_set(r['current'])}) — {r['reason']}")
                if r.get("checks"):
                    lines.append(f"   🔎 the tuner proposed {_fmt_filter_set(r['proposed'])}")
                    lines.extend(_autotune_check_lines(r["checks"]))
    return lines


def _autotune_check_lines(chk) -> list:
    """Discord text of autotune_checks.verify_choice(): the per-filter flips and the walk-forward gate."""
    if not chk:
        return []
    out = []
    mark = {"helps": "✅", "hurts": "❌", "mixed": "▫️", "no_effect": "—"}
    for f in chk["flips"]:
        out.append(f"   {mark.get(f['verdict'], '▫️')} `{f['filter']}` → {'on' if f['to'] else 'off'} alone: net {f['delta']:+.2f}% "
                   f"[early {f['early']:+.2f}% | late {f['late']:+.2f}%] ({f['extra_trades']:+d} trades) — {f['verdict']}")
    if chk.get("trimmed"):
        t = chk["trimmed"]
        out.append(f"   ✂️ trimmed to {', '.join(t['filters'])}: net {t['delta']:+.2f}% [early {t['early']:+.2f}% | late {t['late']:+.2f}%]")
    wf = chk.get("walk_forward")
    if wf:
        out.append(f"   {'✅' if wf['passed'] else '⛔'} walk-forward {wf['verdict']} ({wf['mode']}): switched in {wf['folds_switched']}/{wf['folds']} folds, "
                   f"better in {wf['folds_switched_positive']}; in-sample {wf['in_sample_gain']:+.2f}% → out-of-sample {wf['out_of_sample_gain']:+.2f}%")
    if chk["decision"] == "keep":
        out.append(f"   ⛔ not applied ({chk['blocked_by']}): {chk['reason']}")
    return out


@core.bot.command(name="pinfilter", aliases=["setfilters"])
async def pinfilter_cmd(ctx, ticker: str = "", tf: str = "", *changes):
    """
    Manually sets the entry filters for ONE pair + timeframe (wins over the global
    toggles and over auto-tuned sets).

    Usage:
      !pinfilter ETH/USDT 1h chop=off slope=off   - switch those filters off, keep the rest as they are now
      !pinfilter ETH/USDT 1h chop=on              - switch one on
      !pinfilter ETH/USDT 1h default              - drop the pin (global toggles again)
    Filters: frama slope chop atr htf fake_break liq_sweep hurst. `!autofilter revert` undoes it.
    """
    ticker = ticker.upper()
    tf = tf.lower()
    if [c.lower() for c in changes] == ["default"]:
        # allowed for a pair/timeframe that is no longer tracked, so a leftover pin can always be removed
        if tf not in _cfg.get_filter_overrides()["active"].get(ticker, {}):
            await ctx.send(f"❌ No pinned filter set for {ticker} {tf} (`!autofilter show` lists them).")
            return
        _cfg.set_filter_override(ticker, tf, None)
        await ctx.send(f"🧹 {ticker} {tf}: pin removed — {_fmt_filter_set(_cfg.filter_flags_for(ticker, tf))} (global toggles).")
        return
    if ticker not in TICKERS or tf not in TIMEFRAMES:
        await ctx.send("❌ Usage: `!pinfilter <pair> <tf> <filter>=on|off ...` or `... default`")
        return
    parsed = {}
    for c in changes:
        key, _, val = c.lower().partition("=")
        if key not in FILTER_KEYS or val not in ("on", "off"):
            await ctx.send(f"❌ `{c}` — use `<filter>=on|off`, filters: {', '.join(FILTER_KEYS)}")
            return
        parsed[key] = val == "on"
    if not parsed:
        await ctx.send(f"{ticker} {tf} now: {_fmt_filter_set(_cfg.filter_flags_for(ticker, tf))}")
        return
    flags = _cfg.set_filter_override(ticker, tf, parsed)
    await ctx.send(f"📌 {ticker} {tf} pinned: {_fmt_filter_set(flags)} (`!autofilter revert` undoes)")


@core.bot.command(name="autofilter", aliases=["autotune"])
async def autofilter_cmd(ctx, *args):
    """
    Auto-tunes the entry filters per pair AND per timeframe. For every tracked
    pair x timeframe it runs one dry-run backtest that records every raw trigger
    with the filters that would reject it, tries all 256 on/off combinations of
    the 8 backtestable filters and pins the set with the highest NET PnL
    (fee deducted per trade, AUTOTUNE_FEE_PCT) for that pair/timeframe. Live
    entries and chart lamps then use the pinned set instead of the global toggles.

    Overfitting guards, all in this one run: (1) the set is chosen on the oldest 60% of
    the history and only replaces the current one if it is better beyond noise AND better
    on the newest 40%; (2) every filter the change touches is flipped ALONE on the current
    set and must make more money in BOTH windows (a change that fails is dropped, the rest
    must still help together); (3) the rolling walk-forward of re-tuning this pair/timeframe
    (the same check as !walkfwd) must be "robust". Otherwise the pair/timeframe keeps its
    current filters and the report says which check stopped the change.
    `lenient` lets a change through when the walk-forward is only "inconclusive"/"stable"
    (anything but "not robust").

    Usage:
      !autofilter [pair] [tf] [bars] [lenient] - run + apply (default 6000 bars: the walk-forward needs history)
      !autofilter preview [pair] [tf] [bars]  - same report, nothing applied
      !autofilter full [pair] [tf] [bars]     - apply WITHOUT any out-of-sample check or other check (max in-sample PnL, overfits)
      !autofilter show                        - sets currently pinned per pair/timeframe
      !autofilter revert                      - go back to the state before the last apply
      !autofilter clear                       - drop every pinned set (global toggles again)
    The spread filter is live-only and is never touched.
    """
    args = list(args)
    action = "run"
    if args and args[0].lower() in ("run", "preview", "full", "show", "revert", "clear"):
        action = args.pop(0).lower()

    if action == "show":
        ov = _cfg.get_filter_overrides()
        if not ov["active"]:
            await ctx.send("No pinned filter sets — every pair/timeframe uses the global toggles.")
            return
        lines = ["**🎛️ Pinned filter sets**"]
        for ticker, per_tf in sorted(ov["active"].items()):
            for tf, flags in sorted(per_tf.items()):
                lines.append(f"`{ticker} {tf}`: {_fmt_filter_set(flags)}")
        await _send_chunked(ctx, "\n".join(lines))
        return
    if action in ("revert", "clear"):
        if action == "revert":
            ok = _cfg.revert_filter_overrides()
            await ctx.send("↩️ Reverted to the previous filter sets." if ok else "Nothing to revert.")
        else:
            _cfg.clear_filter_overrides()
            await ctx.send("🧹 Cleared all pinned sets — the global toggles apply everywhere (`!autofilter revert` undoes this).")
        return

    ticker = tf = ""
    num_bars = 6000
    lenient = False
    for a in args:
        # (volume-gate metric names used to be accepted here and silently ignored -
        # run_filter_autotune() doesn't tune the volume gate; that is !volfit)
        if a.lower() == "lenient":
            lenient = True
        elif a.upper() in TICKERS:
            ticker = a.upper()
        elif a.lower() in TIMEFRAMES:
            tf = a.lower()
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, timeframe or bar count "
                           f"(volume-gate metrics belong to `!volfit`).")
            return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)
    apply = action in ("run", "full")
    validate = action != "full"

    try:
        result = await _run_sim_job(
            ctx, "autofilter", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars,
                                "apply": apply, "validate": validate, "lenient": lenient},
            lambda progress: run_filter_autotune(exchange, scope_tickers, scope_tfs, num_bars, progress=progress,
                                                 validate=validate, apply=apply,
                                                 wf_mode="not_worse" if lenient else "robust"),
            intro=(f"⏳ Auto-tuning filters: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars each"
                   f" ({'applying' if apply else 'preview only'}). This takes a while."),
        )
        if result is None:
            return
        applied = result["applied"]
        n_changed = sum(len(v) for v in result["assignments"].values())
        head = [f"**🎛️ Auto filter tuning** — net of {result['fee_pct']}% fee per trade, "
                f"{'validated on the newest 40%' if result['validate'] else 'NO out-of-sample check'}"
                f"{', per-filter + walk-forward checks (' + ('lenient' if result.get('wf_mode') == 'not_worse' else 'strict') + ')' if result.get('checks') else ''}; "
                f"{n_changed} set(s) {'pinned' if applied else 'would change'}\n"]
        short_pairs = [c for c in result["bar_coverage"] if c["got"] < c["requested"]]
        for c in short_pairs:
            head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        lines = head + _autotune_lines(result, applied)
        if not result["results"]:
            lines.append("No pair/timeframe produced a result — see the reasons above (the exchange may not serve that many bars; try fewer).")
        lines.append("\nPnL = unlevered % moves of simulated trades. Small samples can still overfit — "
                     "`!autofilter revert` undoes the last apply; re-run with more `bars` to check stability.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"autofilter command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


_VOL_METRIC_HELP = {
    "bar": "this bar vs the baseline median",
    "smooth": "last 3 bars (mean) vs the baseline median",
    "thin": "price move per unit of volume vs normal (low = big move on thin volume)",
    "how": "this bar vs the same hour of the week over the past weeks",
}


def _fmt_vol_thr(thr) -> str:
    return "off" if not thr else f"{float(thr):.2f}"


def _fmt_vol_rule(rule) -> str:
    """{"metric","threshold"} (or a bare number = bar) -> 'smooth ≥ 0.55' / 'off'."""
    if isinstance(rule, dict):
        thr = rule.get("threshold")
        return "off" if not thr else f"{rule.get('metric', 'bar')} ≥ {float(thr):.2f}"
    return _fmt_vol_thr(rule)


def _volume_status_lines() -> list:
    g = _cfg.get_volume_gate()
    lines = [
        f"**📉 Low-volume gate: {'ON' if g['enabled'] else 'OFF'}**",
        f"default rule `{g['metric']} ≥ {g['threshold']:.2f}` · baseline `{g['baseline_days']}` days "
        f"({g['metric']}: {_VOL_METRIC_HELP[g['metric']]})",
    ]
    pins = g["overrides"]
    if pins:
        lines.append("pinned per pair/timeframe: " + ", ".join(
            f"`{t} {tf}` {_fmt_vol_rule(v)}" for t, per in sorted(pins.items()) for tf, v in sorted(per.items())))
    else:
        lines.append("no pinned rules — every pair/timeframe uses the default (`!volfit` finds them from history)")
    return lines


_ENTRY_MODE_ALIASES = {
    "allow": "allow", "on": "allow",
    "trend": "block_trend", "block_trend": "block_trend",
    "all": "block_all", "off": "block_all", "block_all": "block_all",
}
_ENTRY_MODE_LABEL = {"allow": "On", "block_trend": "Off in TREND", "block_all": "Off (all regimes)"}


def _entry_status_lines() -> list:
    lines = ["**Entry switches**"]
    for k in _cfg.ENTRY_BLOCK_KEYS:
        lines.append(f"`{k}` — {_ENTRY_MODE_LABEL[_cfg.ENTRY_BLOCK.get(k, 'allow')]}")
    over = _cfg.entry_block_overrides_copy()
    rows = [
        f"`{t}` `{tf}` `{k}` — {_ENTRY_MODE_LABEL[m]}"
        for t in sorted(over) for tf in sorted(over[t]) for k, m in sorted(over[t][tf].items())
    ]
    lines.append("")
    lines.append("**Per pair / timeframe overrides** (win over the global mode)" if rows else "No per pair / timeframe overrides.")
    lines.extend(rows)
    return lines


@core.bot.command(name="entry", aliases=["entryblock"])
async def entry_cmd(ctx, *args):
    """
    Entry switches: stop NEW entries of one track+side (open trades are not touched).
    Keys: a_long a_short u_long u_short.  Modes: allow (on) | trend (off in TREND) | all (off).

      !entry                                   - show global switches and overrides
      !entry u_long trend                      - global switch
      !entry ETH/USDT 4h u_long allow          - override for ETH/USDT on 4h only
      !entry BTC 1h u_long trend               - override (pair without /USDT = /USDT)
      !entry ETH/USDT 4h u_long inherit        - remove that override (global applies again)
    An override wins over the global mode for that pair + timeframe, including `allow`.
    Blocked signals are still tracked as shadow records.
    """
    try:
        if not args:
            await _send_long(ctx, "\n".join(_entry_status_lines()))
            return

        if len(args) == 2:
            key, mode_in = args[0].lower(), args[1].lower()
            mode = _ENTRY_MODE_ALIASES.get(mode_in)
            if key not in _cfg.ENTRY_BLOCK_KEYS or mode is None:
                await ctx.send("❌ Usage: `!entry <a_long|a_short|u_long|u_short> <allow|trend|all>`")
                return
            _cfg.ENTRY_BLOCK[key] = mode
            _cfg.save_entry_block()
            await ctx.send(f"✅ Global `{key}` → **{_ENTRY_MODE_LABEL[mode]}**\n" + "\n".join(_entry_status_lines()))
            return

        if len(args) == 4:
            ticker = args[0].upper()
            if "/" not in ticker:
                ticker += "/USDT"
            tf, key, mode_in = args[1].lower(), args[2].lower(), args[3].lower()
            if ticker not in TICKERS:
                await ctx.send(f"❌ `{ticker}` is not tracked. Tracked: {', '.join(TICKERS)}")
                return
            if tf not in TIMEFRAMES:
                await ctx.send(f"❌ Timeframe must be one of: {', '.join(TIMEFRAMES)}")
                return
            if key not in _cfg.ENTRY_BLOCK_KEYS:
                await ctx.send(f"❌ Key must be one of: {', '.join(_cfg.ENTRY_BLOCK_KEYS)}")
                return
            if mode_in in ("inherit", "global", "clear", "reset"):
                mode = None
            else:
                mode = _ENTRY_MODE_ALIASES.get(mode_in)
                if mode is None:
                    await ctx.send("❌ Mode must be allow | trend | all | inherit")
                    return
            _cfg.set_entry_block_override(ticker, tf, key, mode)
            what = "override removed (global applies)" if mode is None else f"**{_ENTRY_MODE_LABEL[mode]}**"
            await ctx.send(f"✅ `{ticker}` `{tf}` `{key}` → {what}\n" + "\n".join(_entry_status_lines()))
            return

        await ctx.send("❌ Usage: `!entry`, `!entry <key> <mode>` or `!entry <pair> <tf> <key> <mode|inherit>`")
    except Exception as e:
        logger.error(f"Entry command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")



@core.bot.command(name="volume", aliases=["volgate"])
async def volume_cmd(ctx, *args):
    """
    Low-volume (thin-liquidity) entry gate. Blocks NEW entries while the signal bar's
    volume is far below the pair's normal (weekends, holidays, dead hours show up as
    a low ratio by themselves - no calendar). Blocked signals are not lost: they are
    tracked as shadow records so you can check later what they would have done.

      !volume                 - status + live ratio of every pair/timeframe
      !volume on | off        - switch the gate
      !volume metric <m>      - default metric: bar | smooth | thin | how
                                (bar = this bar vs baseline, smooth = last 3 bars,
                                 thin = price move per unit of volume,
                                 how = same hour of the week)
      !volume thr <x>         - default minimum value (0 - 5, e.g. 0.5)
      !volume days <n>        - baseline window in days (3 - 60)
      !volume live            - only the live ratios
    The gate is OFF by default. Per-pair metric + threshold come from !volfit.
    """
    try:
        action = args[0].lower() if args else "show"
        if action == "metric":
            m = args[1].lower() if len(args) > 1 else ""
            try:
                _cfg.set_volume_gate(metric=m)
            except ValueError as e:
                await ctx.send(f"❌ {e}")
                return
            await ctx.send("\n".join(_volume_status_lines()))
            return
        if action in ("on", "off"):
            _cfg.set_volume_gate(enabled=(action == "on"))
            await ctx.send(f"📉 Low-volume gate switched **{action.upper()}**.")
            return
        if action in ("thr", "threshold", "days"):
            if len(args) < 2:
                await ctx.send(f"❌ Usage: `!volume {action} <number>`")
                return
            try:
                num = float(args[1].replace(",", "."))
            except ValueError:
                await ctx.send(f"❌ `{args[1]}` is not a number.")
                return
            try:
                if action == "days":
                    _cfg.set_volume_gate(baseline_days=int(num) if num == int(num) else -1)
                else:
                    _cfg.set_volume_gate(threshold=num)
            except ValueError as e:
                await ctx.send(f"❌ {e}")
                return
            await ctx.send("\n".join(_volume_status_lines()))
            return
        if action not in ("show", "status", "live"):
            await ctx.send("❌ Usage: `!volume [on|off|metric <m>|thr <x>|days <n>|live]`")
            return

        lines = [] if action == "live" else _volume_status_lines()
        exchange = core._exchange_ref
        if exchange is None:
            lines.append("❌ Not connected to the exchange yet — live ratios are not available.")
        else:
            g = _cfg.get_volume_gate()
            rows = await volume_gate.current_ratios(exchange, list(TICKERS), list(TIMEFRAMES), g["baseline_days"])
            lines.append("\n**Live volume (last closed bar)** — bar / smooth / thin / how; the metric in force is bold")
            for r in rows:
                vals = r.get("values") or {}
                if r.get("error") or not any(v is not None for v in vals.values()):
                    lines.append(f"`{r['ticker']} {r['tf']}`: n/a ({r.get('error', 'not enough history')})")
                    continue
                shown = " / ".join(
                    (f"**{vals[m]:.2f}**" if m == r["metric"] else f"{vals[m]:.2f}") if vals.get(m) is not None else "–"
                    for m in volume_gate.METRICS)
                mark = "🔻 below" if r["would_block"] else "✅ ok  "
                lines.append(f"`{r['ticker']} {r['tf']}`: {shown} · rule {r['metric']} ≥ {_fmt_vol_thr(r['threshold'])} {mark}")
            if not g["enabled"]:
                lines.append("_The gate is OFF, so nothing is blocked — this is only the preview._")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"volume command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


def _volfit_lines(result: dict, applied: bool) -> list:
    lines = []
    for ticker, per_tf in result["results"].items():
        for tf, r in per_tf.items():
            rec, cur = r["recommended"], r["current"]
            if rec is None:
                lines.append(f"**{ticker} {tf}** ➖ left as is ({_fmt_vol_rule(cur)}) — {r['reason']}")
            elif r["changed"]:
                head = "✅ " + ("pinned" if applied else "would pin")
                lines.append(f"**{ticker} {tf}** {head}: **{_fmt_vol_rule(rec) if rec['threshold'] else 'gate off'}** "
                             f"(was {_fmt_vol_rule(cur)}) — {r['reason']}")
                cs, bs = r.get("chosen_stats"), r["base_stats"]
                if cs:
                    lines.append(f"   {_fmt_autotune_stats('with gate', cs['all'])} | {_fmt_autotune_stats('without ', bs['all'])}")
                    if r["validated"]:
                        lines.append(f"   out-of-sample: {_fmt_autotune_stats('with gate', cs['test'])} | {_fmt_autotune_stats('without ', bs['test'])}")
            else:
                lines.append(f"**{ticker} {tf}** unchanged ({_fmt_vol_rule(cur)}) — {r['reason']}")
            # per-metric verdict: best training gain of each candidate
            if r.get("metrics"):
                parts = []
                for m, mr in r["metrics"].items():
                    if mr["best_threshold"] is not None:
                        parts.append(f"{m} ≥{mr['best_threshold']:.2f} ({mr['best_gain_train']:+.1f}%)")
                    else:
                        parts.append(f"{m} ✗ (top {mr['top_gain_train']:+.1f}%)")
                lines.append("   train: " + " · ".join(parts)
                             + f" — noise bar {r['gain_k']:.2f}σ train / {r['test_k']:.2f}σ test")
            for m, why in (r.get("metrics_unavailable") or {}).items():
                lines.append(f"   {m}: skipped — {why}")
            dt = r["by_daytype"]
            if dt["weekend"]["n"] and dt["weekday"]["n"]:
                lines.append(f"   weekend trades: n={dt['weekend']['n']} avg={dt['weekend']['avg']:+.2f}% · "
                             f"weekdays: n={dt['weekday']['n']} avg={dt['weekday']['avg']:+.2f}% (net of fee)")
            wb = r.get("weekend_blocked")
            if wb and wb["blocked"]:
                lines.append(f"   with {wb['metric']} ≥ {wb['threshold']:.2f} the gate would have removed {wb['blocked']} trades, "
                             f"{wb['weekend']} of them on weekends (UTC)")
    return lines


@core.bot.command(name="volfit", aliases=["voltune"])
async def volfit_cmd(ctx, *args):
    """
    Finds the low-volume gate's METRIC and threshold per pair AND timeframe from
    history. For every tracked pair x timeframe it runs one dry-run backtest that
    records every raw trigger with four volume readings (bar, smooth, thin, how - see
    !volume), replays a grid of thresholds (0.30 - 0.90) for each on top of the
    pair's CURRENT filter set and compares the net PnL (fee deducted).

    Overfitting guard (the sample is small): the threshold is chosen on the oldest
    60% of the history and must (1) beat noise, (2) block enough trades to be
    measurable, (3) sit on a plateau - its neighbours must gain too, and (4) be
    confirmed on the newest 40%. The more metrics are compared, the higher the noise
    bar, and only the single best metric is tested on the newest 40% (no second
    chances). Otherwise the gate stays OFF for that pair/timeframe
    - "no threshold helps" is a normal, honest result.

    Usage:
      !volfit [pair] [tf] [bars] [metric ...] - run + pin (default 3000 bars, all four
                                            metrics; name one or more to restrict, e.g. `smooth how`)
      !volfit preview [pair] [tf] [bars]  - same report, nothing pinned
      !volfit full [pair] [tf] [bars]     - pin WITHOUT the out-of-sample check (overfits)
      !volfit show                        - pinned thresholds
      !volfit revert                      - back to the state before the last apply
      !volfit clear                       - drop every pin (default threshold again)
    Pins do nothing while the gate is off (`!volume on`).
    """
    args = list(args)
    action = "run"
    if args and args[0].lower() in ("run", "preview", "full", "show", "revert", "clear"):
        action = args.pop(0).lower()

    if action == "show":
        await _send_chunked(ctx, "\n".join(_volume_status_lines()))
        return
    if action in ("revert", "clear"):
        if action == "revert":
            ok = _cfg.revert_volume_thresholds()
            await ctx.send("↩️ Reverted to the previous volume rules." if ok else "Nothing to revert.")
        else:
            _cfg.clear_volume_thresholds()
            await ctx.send("🧹 Cleared all pinned volume rules — the default applies everywhere (`!volfit revert` undoes this).")
        return

    ticker = tf = ""
    num_bars = 3000
    metrics: list = []
    for a in args:
        if a.upper() in TICKERS:
            ticker = a.upper()
        elif a.lower() in TIMEFRAMES:
            tf = a.lower()
        elif a.lower() in _cfg.VOLUME_GATE_METRICS:
            if a.lower() not in metrics:
                metrics.append(a.lower())
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, timeframe, bar count "
                           f"or metric ({', '.join(_cfg.VOLUME_GATE_METRICS)}).")
            return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)
    apply = action in ("run", "full")
    validate = action != "full"

    try:
        result = await _run_sim_job(
            ctx, "volfit", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars,
                            "apply": apply, "validate": validate, "metrics": metrics or None},
            lambda progress: run_volume_autotune(exchange, scope_tickers, scope_tfs, num_bars, progress=progress,
                                                 validate=validate, apply=apply, metrics=metrics or None),
            intro=(f"⏳ Fitting the low-volume metric + threshold ({', '.join(metrics) if metrics else 'all four metrics'}): {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars each"
                   f" ({'applying' if apply else 'preview only'}). This takes a while."),
        )
        if result is None:
            return
        applied = result["applied"]
        n_changed = sum(len(v) for v in result["assignments"].values())
        head = [f"**📉 Volume threshold fit** — baseline {result['baseline_days']} days, net of {result['fee_pct']}% fee per trade, "
                f"{'validated on the newest 40%' if result['validate'] else 'NO out-of-sample check'}; "
                f"{n_changed} rule(s) {'pinned' if applied else 'would change'}\n"]
        for c in [c for c in result["bar_coverage"] if c["got"] < c["requested"]]:
            head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        lines = head + _volfit_lines(result, applied)
        if not result["results"]:
            lines.append("No pair/timeframe produced a result — see the reasons above (the exchange may not serve that many bars; try fewer).")
        if applied and not result["gate_enabled"]:
            lines.append("\n⚠️ The gate is **OFF** — the pinned thresholds do nothing until you run `!volume on`.")
        lines.append("\nPnL = unlevered % moves of simulated trades. Small samples can still overfit — "
                     "`!volfit revert` undoes the last apply; re-run with more `bars` to check stability.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"volfit command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


_IND_SHORT = {"FRAMA_LEN": "FRAMA len", "FRAMA_MULT": "FRAMA mult", "MFI_LEN": "MFI len", "AND_LEN": "Andean len",
              "AND_SIG_LEN": "Andean sig", "UT_SENSITIVITY": "UT sens", "UT_PERIOD": "UT period"}


def _fmt_ind_params(p: dict, ref: dict = None) -> str:
    """`FRAMA len 34, MFI len 6 ...`; with `ref`, only the values that differ from it."""
    keys = [k for k in _IND_SHORT if k in p and (ref is None or p[k] != ref.get(k))]
    return ", ".join(f"{_IND_SHORT[k]} {p[k]:g}" for k in keys) or "same as live"


def _indoptim_lines(result: dict) -> list:
    lines = []
    for ticker, per_tf in result["results"].items():
        for tf, r in per_tf.items():
            cs = r["current_stats"]
            if r["changed"]:
                bs = r["best_stats"]
                lines.append(f"**{ticker} {tf}** ✅ worth a forward test: {_fmt_ind_params(r['chosen'], r['current'])}")
                lines.append(f"   {_fmt_autotune_stats('now ', bs['all'])} | {_fmt_autotune_stats('was ', cs['all'])}")
                lines.append(f"   out-of-sample: {_fmt_autotune_stats('now ', bs['test'])} | {_fmt_autotune_stats('was ', cs['test'])}")
                pl = r.get("plateau") or {}
                if pl.get("share_better") is not None:
                    lines.append(f"   stability: {pl['share_better']:.0%} of {pl['n']} neighbouring settings also beat the live ones")
            else:
                lines.append(f"**{ticker} {tf}** unchanged — {r['reason']}")
                if r.get("best") and r["best"] != r["current"]:
                    lines.append(f"   (best raw candidate: {_fmt_ind_params(r['best'], r['current'])} — rejected)")
    return lines


@core.bot.command(name="indoptim", aliases=["optind", "indopt"])
async def indoptim_cmd(ctx, *args):
    """
    Indicator optimizer, PER PAIR AND TIMEFRAME - PREVIEW ONLY, nothing is changed.
    Backtests a spread of FRAMA / MFI / Andean / UT Bot settings (the live ones are
    always one of them) on real history, with each pair's current filter set and fee
    deducted, and reports whether other settings would have traded better.

    Overfitting guards: the winner is picked on the oldest 60% of the bars only, must
    beat the live settings by more than the noise, must confirm that on the newest 40%,
    and must sit on a plateau (its neighbouring settings must also do well). Most pairs
    will honestly report "unchanged" - that is the guards working.

    Usage: !indoptim [pair] [tf] [bars] [trials=N]
      !indoptim BTC/USDT 4h 6000       - one pair/timeframe, more history
      !indoptim BTC/USDT 4h trials=120 - wider search (default 60 sets per pair/tf)
    Shares the one-at-a-time simulation slot with !tp1sim / !compsim / !filtersim / !autofilter.
    """
    ticker = tf = ""
    num_bars = 3000
    trials = _cfg.INDOPT_TRIALS
    for a in args:
        if a.lower().startswith("trials="):
            try:
                trials = max(8, min(400, int(a.split("=", 1)[1])))
            except ValueError:
                await ctx.send(f"❌ `{a}` — use `trials=<number>`.")
                return
        elif a.upper() in TICKERS:
            ticker = a.upper()
        elif a.lower() in TIMEFRAMES:
            tf = a.lower()
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, timeframe, bar count or `trials=N`.")
            return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)

    try:
        result = await _run_sim_job(
            ctx, "indoptim", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "trials": trials},
            lambda progress: run_indicator_optimize(exchange, scope_tickers, scope_tfs, num_bars,
                                                    progress=progress, trials=trials),
            intro=(f"⏳ Optimizing indicators: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars, "
                   f"~{trials} settings each (preview only, nothing is changed). This takes a while."),
        )
        if result is None:
            return
        n_ok = sum(1 for per_tf in result["results"].values() for r in per_tf.values() if r["changed"])
        head = [f"**🧪 Indicator optimizer** — net of {result['fee_pct']}% fee per trade, validated on the newest 40%; "
                f"{n_ok} pair/timeframe(s) with a candidate worth testing\n"]
        for c in result["bar_coverage"]:
            if c["got"] < c["requested"]:
                head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        lines = head + _indoptim_lines(result)
        if not result["results"]:
            lines.append("No pair/timeframe produced a result — see the reasons above (the exchange may not serve that many bars; try fewer).")
        lines.append("\nNothing was applied: indicator settings are global in the live bot. Treat a ✅ as a candidate to "
                     "forward-test (e.g. on the TradingView indicator), not a guarantee — the best of dozens of tries is optimistic by construction.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"indoptim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


def _autopsy_exit_lines(ex) -> list:
    """Discord text of autopsy.exit_autopsy(): how the taken trades ended, the pure losers
    (stopped before TP1), the winners' dips, and the tighter-stop what-if."""
    if not ex:
        return []
    if not ex.get("available"):
        return ["   🚪 exits: not available (re-run the backtest with the current version)"]
    mix = ex["mix"]
    out = ["   🚪 how the trades ended (net of fee): " + ", ".join(
        f"{k} ×{v['n']} ({v['net']:+.1f}%)" for k, v in mix.items() if v["n"])]
    nv = ex["never_tp1"]
    if nv["n"]:
        b = nv["progress_to_tp1"]
        out.append(f"   ❌ stopped before TP1: {nv['n']} ({nv['share_of_trades']:.0%} of trades, net {nv['net']:+.1f}%, "
                   f"avg stop {nv['avg_sl_pct']:.2f}%), median {nv['median_bars']} bars; "
                   f"stopped within {nv['fast_stop']['bars']} bars: {nv['fast_stop']['share']:.0%}")
        out.append("      how far they got toward TP1 before the stop: " + ", ".join(f"{k} ×{v}" for k, v in b.items())
                   + f" — at least half way: {nv['near_miss']['share']:.0%} "
                     f"(early {nv['near_miss']['by_window']['early']:.0%} | late {nv['near_miss']['by_window']['late']:.0%})")
        out.append(f"      price reached TP1 AFTER the stop: {nv['shakeout_tp1']['share']:.0%} "
                   f"(early {nv['shakeout_tp1']['by_window']['early']:.0%} | late {nv['shakeout_tp1']['by_window']['late']:.0%}), "
                   f"TP2: {nv['shakeout_tp2']['share']:.0%} — an upper bound for 'the stop was too tight': the path after the stop is not replayed")
    h = ex["winners_heat"]
    if h["n"]:
        out.append(f"   🔥 of the {h['n']} trades that reached TP1, {h['dip_ge_50']:.0%} dipped ≥50% of the way to the stop "
                   f"and {h['dip_ge_75']:.0%} ≥75% (median {h['median_dip']:.0%})")
    te = ex.get("tighter_exact")
    if te:
        chk = te["check"]
        if chk["mismatch"]:
            out.append(f"   ⚠️ the bar-by-bar replay does not reproduce {chk['mismatch']} of {chk['n']} recorded trades — do not trust the stop numbers below")
        for t in te["factors"]:
            out.append(f"   ✂️ stop at {t['factor']:g}× (replayed bar by bar){' — WIDER' if t['factor'] > 1 else ''}: {t['bot_rule']['all']:+.1f}% "
                       f"[early {t['bot_rule']['early']:+.1f}% | late {t['bot_rule']['late']:+.1f}%]; strict same-bar=stop "
                       f"{t['strict']['all']:+.1f}% [early {t['strict']['early']:+.1f}% | late {t['strict']['late']:+.1f}%]; "
                       f"{t['saved']} trades better / {t['cut_winners']} worse of {t['n']} ({t['ambiguous']} same-bar); "
                       f"net after {t['net_after']:+.1f}%")
        out.append("      same trades assumed — an earlier exit could free a slot for a skipped signal (not modelled)")
        return out
    for t in ex["tighter_sl"]:
        out.append(f"   ✂️ stop at {t['factor']:g}× its distance: trades that never reached TP1 {t['exact']['all']:+.1f}% exact "
                   f"[early {t['exact']['early']:+.1f}% | late {t['exact']['late']:+.1f}%] ({t['stopped_never_tp1']} stopped earlier); "
                   f"{t['deep_dips_after_tp1']} trades that reached TP1 dipped that deep (worst case {t['worst_extra']['all']:+.1f}% "
                   f"if all of them dipped BEFORE TP1) → total between {t['worst_case']['all']:+.1f}% and {t['exact']['all']:+.1f}% "
                   f"[worst case early {t['worst_case']['early']:+.1f}% | late {t['worst_case']['late']:+.1f}%]")
    return out


def _autopsy_lines(result: dict) -> list:
    """Discord text of run_autopsy(): per pair/timeframe the trade split, the states that
    lost more than average (✅ = in both the early and the late part of the history), the
    missed-reversal count with reasons, and what the indicators showed at the worst cases."""
    lines = []
    for ticker, per_tf in result["results"].items():
        for tf, r in per_tf.items():
            tr, lg = r["trades"], r["legs"]
            lines.append(f"\n**{ticker} {tf}** — {tr['n']} signals taken ({tr['winners']} won / {tr['losers']} lost, "
                         f"net {tr['total_net']:+.2f}%), {lg['total']} swings ≥ {lg['pivot_atr_mult']:g}×ATR: "
                         f"{lg['caught']} caught, {lg['missed']} missed")
            if lg["reasons"]:
                lines.append("   missed because: " + "; ".join(f"{k} ×{v}" for k, v in list(lg["reasons"].items())[:5]))
            if r.get("filter_cf"):
                lines.append("   🎚️ what if ONE filter were off (same triggers, one position at a time; net of fee):")
                verdict = {"off_helps": "✅ off would help in both windows", "keeps_value": "🛡️ earns its keep (worse off in both)",
                           "mixed": "▫️ windows disagree", "no_effect": "— no effect"}
                for c in r["filter_cf"]:
                    lines.append(f"   `{c['filter']}` off: {c['extra_trades']:+d} trades, net {c['delta']:+.1f}% "
                                 f"[early {c['early']['delta']:+.1f}% ({c['early']['extra']:+d}) | "
                                 f"late {c['late']['delta']:+.1f}% ({c['late']['extra']:+d})] {verdict[c['verdict']]}")
            if r.get("skipped_features"):
                lines.append("   (not tested, an enabled filter already decides them: " + ", ".join(r["skipped_features"]) + ")")
            lines.extend(_autopsy_exit_lines(r.get("exits")))
            lf = r["loser_features"]
            lines.append(f"   📉 states that lost more (average trade loses {lf['base_loss_rate']:.0%}; "
                         f"{lf['n_tested']} states tested):")
            shown = 0
            for c in lf["candidates"]:
                if c["lift"] <= 1.0 or c["skip_gain"] <= 0:
                    continue
                mark = "✅" if c["holds"] else "▫️"
                lines.append(f"   {mark} {c['feature']}=`{c['value']}` n={c['n']} loses {c['loss_rate']:.0%} "
                             f"(×{c['lift']:.1f}, z={c['z']:.1f}), skipping it = {c['skip_gain']:+.2f}% "
                             f"[early {-c['early']['net']:+.1f}% n={c['early']['n']} | late {-c['late']['net']:+.1f}% n={c['late']['n']}]")
                shown += 1
                if shown >= 4:
                    break
            if not shown:
                lines.append("   nothing stands out")
            mf = r["missed_features"]
            lines.append(f"   🔄 states over-represented at MISSED reversals (base {mf['base_missed_share']:.0%} missed):")
            shown = 0
            for c in mf["candidates"]:
                if c["lift"] <= 1.0:
                    continue
                mark = "✅" if c["holds"] else "▫️"
                lines.append(f"   {mark} {c['feature']}=`{c['value']}` {c['missed']}/{c['n']} missed (×{c['lift']:.1f}, z={c['z']:.1f})")
                shown += 1
                if shown >= 4:
                    break
            if not shown:
                lines.append("   nothing stands out")
            ex = r["examples"]
            if ex["worst_trades"]:
                w = ex["worst_trades"][0]
                lines.append(f"   worst signal: {w['ts']} {w['track'].upper()}-{w['side']} {w['net']:+.2f}% — "
                             + ", ".join(f"{k} {v}" for k, v in w["snap"].items() if v != "na"))
            if ex["biggest_missed"]:
                m = ex["biggest_missed"][0]
                why = "no trigger" if m["status"] == "none" else "track busy" if m["status"] == "busy" else "filter " + "+".join(m["blockers"])
                lines.append(f"   biggest miss: {m['ts']} {m['side']} {m['leg_pct']:.1f}% over {m['bars']} bars ({why}) — "
                             + ", ".join(f"{k} {v}" for k, v in m["snap"].items() if v != "na"))
    return lines


@core.bot.command(name="autopsy", aliases=["postmortem"])
async def autopsy_cmd(ctx, *args):
    """
    Signal autopsy - MEASUREMENT ONLY, nothing is changed. For each pair/timeframe it
    replays the history with the pair's current filter set and answers two questions:

      1. LOSING signals - what did FRAMA / MFI / Andean / UT Bot / Hurst / CHOP / regime / HTF
         show on the signal bar, and which states lose more often than the average trade?
      2. MISSED reversals - for every swing of at least N x ATR, did a signal catch its
         start? If not: no trigger fired, a filter rejected it, or the track was busy - and
         what did the indicators show a couple of bars after the turn?

    A state marked ✅ lost money in BOTH the oldest 60% and the newest 40% of the history.
    Dozens of states are tested, so some look good by chance - treat ✅ as a candidate to
    forward-test, not a finding.

    Usage: !autopsy [pair] [tf] [bars] [swing=N]
      !autopsy ETH/USDT 4h 9900   - one pair/timeframe, long history
      !autopsy swing=2            - smaller swings count as reversals (default 3 x ATR)
    Shares the one-at-a-time simulation slot with !tp1sim / !compsim / !filtersim / !indoptim.
    """
    ticker = tf = ""
    num_bars = 3000
    swing = 3.0
    for a in args:
        if a.lower().startswith("swing="):
            try:
                swing = float(a.split("=", 1)[1])
            except ValueError:
                swing = 0.0
            if not (1.0 <= swing <= 10.0):
                await ctx.send(f"❌ `{a}` — use `swing=<1..10>` (swing size in ATRs).")
                return
        elif a.upper() in TICKERS:
            ticker = a.upper()
        elif a.lower() in TIMEFRAMES:
            tf = a.lower()
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, timeframe, bar count or `swing=N`.")
            return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)

    try:
        result = await _run_sim_job(
            ctx, "autopsy", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "swing": swing},
            lambda progress: run_autopsy(exchange, scope_tickers, scope_tfs, num_bars, progress=progress,
                                         pivot_atr_mult=swing),
            intro=(f"⏳ Autopsy: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars, swings ≥ {swing:g}×ATR "
                   f"(measurement only, nothing is changed)."),
        )
        if result is None:
            return
        head = [f"**🔬 Signal autopsy** — net of {result['fee_pct']}% fee per trade, early window = oldest "
                f"{result['train_fraction']:.0%} of the bars, late = the rest"]
        for c in result["bar_coverage"]:
            if c["got"] < c["requested"]:
                head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        lines = head + _autopsy_lines(result)
        if not result["results"]:
            lines.append("No pair/timeframe produced a result — see the reasons above.")
        lines.append("\nNothing was applied. ✅ = the state lost money (or was over-represented among missed turns) in both "
                     "windows; many states are tested, so expect some to look good by chance — forward-test before acting.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"autopsy command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


_MS_GRADE = {"both": "✅", "turn": "🟦", "trade": "🟨", "none": "▫️"}


def _missedsim_lines(result: dict) -> list:
    """Discord text of run_missedsim(): per pair/timeframe the swing split, the base rates, and the
    strongest states (✅ = marks turns AND the bracket trade paid, early and late)."""
    lines = []
    for ticker, per_tf in result["results"].items():
        for tf, r in per_tf.items():
            lg, bs, br = r["legs"], r["baseline"], r["bracket"]
            lines.append(f"\n**{ticker} {tf}** — {lg['total']} swings ≥ {r['pivot_atr_mult']:g}×ATR: {lg['caught']} caught, "
                         f"{lg['filtered']} filtered, {lg['busy']} busy, **{lg['none']} no trigger**; control = {bs['all']['ctrl']} "
                         f"bars (every {r['stride']}th, both sides)")
            lines.append(f"   base: a bar is a turn start {bs['all']['turn_rate']:.2%} of the time; a plain {br['sl_atr']:g}/{br['tp_atr']:g}×ATR "
                         f"bracket wins {bs['all']['win']:.0%}, avg {bs['all']['avg_net']:+.3f}% net")
            g = r["grades"]
            lines.append(f"   {r['n_tested']} states tested ({r['n_singles']} single, {r['n_pairs']} pairs): "
                         f"✅ {g['both']} · 🟦 turn only {g['turn']} · 🟨 trade only {g['trade']}")
            shown = 0
            for c in r["candidates"]:
                if c["grade"] == "none":
                    continue
                a, e, l = c["all"], c["early"], c["late"]
                lines.append(f"   {_MS_GRADE[c['grade']]} `{c['feature']}` = `{c['value']}` — {c['n_legs']} swings ({c['n_none']} no trigger, "
                             f"Σ leg size {c['none_leg_pct']:.0f}%), turn ×{a['lift']:.1f} (z={a['z']:.1f}) "
                             f"[early ×{e['lift']:.1f} | late ×{l['lift']:.1f}]; bracket avg {a['avg_net']:+.3f}% (t={a['t']:.1f}) "
                             f"[early {e['avg_net']:+.3f}% n={e['ctrl']} | late {l['avg_net']:+.3f}% n={l['ctrl']}]")
                shown += 1
                if shown >= 6:
                    break
            if not shown:
                lines.append("   no state stands out")
            lines.append("   → " + ("candidates to forward-test (not a finding)" if g["both"] else
                                      "nothing holds - no new signal type is justified by these features on this pair"))
    cons = result.get("consistent") or []
    if cons:
        lines.append("\n**🔗 Holds on every pair of the same timeframe:**")
        for c in cons:
            lines.append(f"   ✅ {c['tf']}: `{c['feature']}` = `{c['value']}` ({', '.join(c['pairs'])})")
    return lines


@core.bot.command(name="missedsim", aliases=["missed"])
async def missedsim_cmd(ctx, *args):
    """
    Missed-reversal structure study - MEASUREMENT ONLY, nothing is changed. Most of what the
    bot loses is not on filters or stops but on reversals where no trigger fired at all. This
    asks whether those turns share a structure that a NEW signal type could use:

      1. For every swing of at least N x ATR the market state 2 bars after the turn is read
         (data up to that bar only): length and size of the trend it reverses, ATR percentile
         and direction, volume spike / dry-up, a sweep of the 100-bar extreme, position against
         the volume-profile band and POC, MFI / Andean divergence, a CHoCH-like break, a
         fair-value gap, the session, plus the usual FRAMA / MFI / Andean / UT / Hurst / CHOP
         states.
      2. The same states are read on a sample of ordinary bars (control) and a plain bracket
         trade (stop = target = 1.5 x ATR) is simulated from each.
      3. A state is ✅ only if it marks turns more often than the control AND the bracket trade
         paid (net of fee) in BOTH the older 60% and the newest 40% of the history. Pairs of
         states are tried only for the strongest singles. 🟦 = marks turns but did not pay (a
         turn leaves traces in the bars after it, so this alone is weak), 🟨 = paid but does not mark turns.

    "Nothing holds" is a valid result: it means no new signal type is justified.

    Usage: !missedsim [pair] [tf] [bars] [swing=N]
      !missedsim ETH/USDT 4h 9900   - one pair/timeframe, long history
      !missedsim swing=2            - smaller swings count as reversals (default 3 x ATR)
    Shares the one-at-a-time simulation slot with !autopsy / !tp1sim / !compsim / !filtersim / !indoptim.
    """
    ticker = tf = ""
    num_bars = 3000
    swing = 3.0
    for a in args:
        if a.lower().startswith("swing="):
            try:
                swing = float(a.split("=", 1)[1])
            except ValueError:
                swing = 0.0
            if not (1.0 <= swing <= 10.0):
                await ctx.send(f"❌ `{a}` — use `swing=<1..10>` (swing size in ATRs).")
                return
        elif a.upper() in TICKERS:
            ticker = a.upper()
        elif a.lower() in TIMEFRAMES:
            tf = a.lower()
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, timeframe, bar count or `swing=N`.")
            return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)

    try:
        result = await _run_sim_job(
            ctx, "missedsim", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "swing": swing},
            lambda progress: run_missedsim(exchange, scope_tickers, scope_tfs, num_bars, progress=progress,
                                           pivot_atr_mult=swing),
            intro=(f"⏳ Missed-reversal study: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars, swings ≥ {swing:g}×ATR "
                   f"(measurement only, nothing is changed)."),
        )
        if result is None:
            return
        head = [f"**🧭 Missed-reversal structure** — net of {result['fee_pct']}% fee per trade, early window = oldest "
                f"{result['train_fraction']:.0%} of the bars, late = the rest"]
        for c in result["bar_coverage"]:
            if c["got"] < c["requested"]:
                head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        lines = head + _missedsim_lines(result)
        if not result["results"]:
            lines.append("No pair/timeframe produced a result — see the reasons above.")
        lines.append("\nNothing was applied. Dozens of states are tested, so a few look good by chance — forward-test before building anything.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"missedsim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


_HTF_VERDICT = {"helps": "✅ helps", "hurts": "❌ hurts", "mixed": "🟨 mixed"}


def _htfsim_lines(result: dict) -> list:
    """Discord text of htfsim.run_htfsim(): per pair/timeframe one line per HTF variant."""
    lines = []
    for ticker, per_tf in result["results"].items():
        for tf, r in per_tf.items():
            live = "on" if r["htf_filter_on_live"] else "OFF (forced on for this comparison)"
            lines.append(f"\n**{ticker} {tf}** — current HTF **{r['base'].upper()}** · HTF filter in the live set: {live}")
            for v in r["variants"]:
                label = "HTF filter off" if v["name"] == "off" else f"HTF {v['name']}" + (" (current)" if v["is_base"] else "")
                tot, ea, la = v["total"], v["early"], v["late"]
                row = (f"• {label}: n={tot['n']}, win {tot['win_rate']:.0%}, avg {tot['avg']:+.3f}%, "
                       f"net {tot['total']:+.2f}%  [early {ea['total']:+.2f}% n={ea['n']} | late {la['total']:+.2f}% n={la['n']}]")
                d = v.get("delta")
                if d:
                    z = f", z={d['z']:+.1f}" if d["z"] is not None else ""
                    row += (f"\n   vs current: {d['gain']:+.2f}%{z} · early {d['early']:+.2f}% / late {d['late']:+.2f}% "
                            f"· {d['extra_trades']:+d} trades → {_HTF_VERDICT[d['verdict']]}")
                lines.append(row)
    cons = result.get("consistent") or []
    if cons:
        lines.append("\n🔗 **Helps on every pair of the same timeframe:**")
        for c in cons:
            what = "switching the HTF filter off" if c["htf"] == "off" else f"HTF {c['htf']}"
            lines.append(f"✅ {c['tf']}: {what} ({', '.join(c['pairs'])})")
    else:
        lines.append("\nNo variant beats the current HTF in both windows on every pair of a timeframe.")
    return lines


@core.bot.command(name="htfsim", aliases=["htfcheck"])
async def htfsim_cmd(ctx, *args):
    """
    Which higher timeframe should the HTF filter look at? MEASUREMENT ONLY - nothing is applied.
    One HTF (!htf, default 1d) serves every trading timeframe today. This replays each pair/timeframe's
    CURRENT filter set (HTF filter forced on) with other HTF candidates and with the HTF filter off,
    and compares the net PnL (fee per trade deducted) with the current HTF in the older 60% and the
    newest 40% of the history. A candidate is ✅ only if it earns more in BOTH windows; the last
    lines list what helps on every pair of the same timeframe.

    Usage: !htfsim [pair] [tf] [bars] [htf=4h,6h]
      !htfsim 1h 9900          - every pair on 1h, long history, candidate 4h
      !htfsim htf=4h,6h,12h    - several candidates at once (2h 4h 6h 12h 1d 3d 1w)
    A candidate must be longer than the trading timeframe (4h trades are skipped for a 4h candidate).
    Shares the one-at-a-time simulation slot with !autopsy / !tp1sim / !compsim / !filtersim / !indoptim.
    """
    import htfsim
    ticker = tf = ""
    num_bars = 6000
    raw_htf = None
    for a in args:
        if a.lower().startswith("htf="):
            raw_htf = a.split("=", 1)[1]
        elif a.upper() in TICKERS:
            ticker = a.upper()
        elif a.lower() in TIMEFRAMES:
            tf = a.lower()
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, timeframe, bar count or `htf=4h,6h`.")
            return
    try:
        candidates = htfsim.parse_candidates(raw_htf)
    except ValueError as e:
        await ctx.send(f"❌ {e}")
        return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)

    try:
        result = await _run_sim_job(
            ctx, "htfsim", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "htf": ",".join(candidates)},
            lambda progress: htfsim.run_htfsim(exchange, scope_tickers, scope_tfs, num_bars, progress=progress,
                                               candidates=candidates),
            intro=(f"⏳ HTF check: current HTF {_cfg.htf_summary()} vs {', '.join(candidates)} and filter off — "
                   f"{len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars (measurement only, nothing is changed)."),
        )
        if result is None:
            return
        head = [f"**🧬 HTF timeframe** — net of {result['fee_pct']}% fee per trade, early window = oldest "
                f"{result['train_fraction']:.0%} of the bars, late = the rest"]
        for c in result["bar_coverage"]:
            if c["got"] < c["requested"]:
                head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        lines = head + _htfsim_lines(result)
        if not result["results"]:
            lines.append("No pair/timeframe produced a result — see the reasons above.")
        lines.append("\nNothing was applied. A different HTF per timeframe would need a per-timeframe setting first.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"htfsim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


_TRAIL_VERDICT = {"helps": "✅", "hurts": "❌", "mixed": "🟨"}


def _trailsim_lines(result: dict) -> list:
    """Discord text of trailsim.run_trailsim(): per pair/timeframe one line per trailing variant."""
    lines = []
    for ticker, per_tf in result["results"].items():
        for tf, r in per_tf.items():
            chk = r["check"]
            warn = f" ⚠️ replay differs from the backtest on {chk['mismatch']}/{chk['replayed']} trades" if chk["mismatch"] else ""
            b = r["baseline"]
            lines.append(f"\n**{ticker} {tf}** — current exits: {b['n']} taken trades, net {b['total']:+.2f}%, "
                         f"avg {b['avg']:+.3f}%{warn}")
            for v in r["taken"]:
                z = f", z={v['z']:+.1f}" if v["z"] is not None else ""
                top = f", top-5 trades = {v['top5_share']:.0%} of the gain" if v["top5_share"] is not None else ""
                lines.append(
                    f"• {v['name']}: {v['gain']:+.2f}%{z} (n={v['n']}, better {v['better']} / worse {v['worse']}){top}"
                    f"  [early {v['d_early']:+.2f}% | late {v['d_late']:+.2f}%] {_TRAIL_VERDICT[v['verdict']]}")
            grid = r.get("grid")
            if grid:
                fr = grid["fracs"]
                lines.append("   exit grid (gain vs current, taken trades; rows = TP2 as x TP1, columns = stop after TP1 as a fraction of TP1):")
                lines.append("   " + "`TP2      " + "".join(f"{f:>13}" for f in fr) + "`")
                for k2 in grid["tp2_values"]:
                    cells = {c["frac"]: c for c in grid["taken"] if c["tp2"] == k2}
                    label = "current" if k2 is None else f"{k2:g}x"
                    row = "".join(
                        f"{cells[f]['gain']:>+8.1f}% {_TRAIL_VERDICT[cells[f]['verdict']]}" if not cells[f]["is_current"] else f"{'—':>11}  "
                        for f in fr)
                    lines.append(f"   `{label:<8} {row}`")
            allv = {v["name"]: v for v in r["all"]}
            if allv:
                lines.append("   all raw triggers: " + " · ".join(
                    f"{n.replace(', no TP2', '')} {v['gain']:+.1f}% {_TRAIL_VERDICT[v['verdict']]}" for n, v in allv.items()))
    gcons = result.get("grid_consistent") or []
    if gcons:
        lines.append("\n🔗 **Exit grid — helps (both windows, still positive without the 5 best trades) on every pair of the same timeframe:**")
        for c in gcons:
            tp2 = "current TP2" if c["tp2"] is None else f"TP2 {c['tp2']:g}x TP1"
            lines.append(f"✅ {c['tf']}: {tp2}, stop after TP1 at {c['frac']:g} of TP1 ({', '.join(c['pairs'])})")
    else:
        lines.append("\nNo exit-grid cell passes the strict rule on every pair of a timeframe.")
    cons = result.get("consistent") or []
    if cons:
        lines.append("\n🔗 **Beats the current exits in both windows on every pair of the same timeframe:**")
        for c in cons:
            lines.append(f"✅ {c['tf']}: {c['variant']} ({', '.join(c['pairs'])})")
    else:
        lines.append("\nNo variant beats the current exits in both windows on every pair of a timeframe.")
    return lines


@core.bot.command(name="trailsim", aliases=["trailcheck"])
async def trailsim_cmd(ctx, *args):
    """
    Would a trailing stop on the second half of the position beat the fixed TP2? MEASUREMENT ONLY - nothing
    is applied. Today TP1 banks half, the stop moves to entry + TP1_SL_FRACTION x TP1 and the rest waits for TP2.
    This replays the pair's taken trades (current filter set) bar by bar with a trailing stop after TP1
    (best excursion - m x ATR, m = 1.5 / 2 / 3, with or without the fixed TP2, 20 or 40 bars) and compares the
    net PnL (fee per trade, slippage on the trailing fills) with the recorded exits in the older 60% and the
    newest 40% of the history. A variant is ✅ only if it earns more in BOTH windows; the share of the gain made
    by the five best trades is shown - a gain made of a few runners is not a rule. All raw triggers are
    replayed too as a robustness check.

    Usage: !trailsim [pair] [tf] [bars] [slip=0.03]
      !trailsim                - every pair and timeframe, 9900 bars
      !trailsim ETH/USDT 4h    - one pair and timeframe
      !trailsim slip=0.1       - slippage per trailing fill, % of price (0..1)
    Shares the one-at-a-time simulation slot with !autopsy / !tp1sim / !htfsim / !filtersim / !indoptim.
    """
    import trailsim
    ticker = tf = ""
    num_bars = 9900
    slip = trailsim.DEFAULT_SLIP_PCT
    for a in args:
        if a.lower().startswith("slip="):
            try:
                slip = float(a.split("=", 1)[1])
            except ValueError:
                await ctx.send(f"❌ `{a}` is not a number.")
                return
            if not 0 <= slip <= 1:
                await ctx.send("❌ slip must be between 0 and 1 (% of price).")
                return
        elif a.upper() in TICKERS:
            ticker = a.upper()
        elif a.lower() in TIMEFRAMES:
            tf = a.lower()
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, timeframe, bar count or `slip=0.03`.")
            return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)

    try:
        result = await _run_sim_job(
            ctx, "trailsim", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "slip": slip},
            lambda progress: trailsim.run_trailsim(exchange, scope_tickers, scope_tfs, num_bars, progress=progress,
                                                   slip_pct=slip),
            intro=(f"⏳ Trailing-stop check: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars "
                   f"(measurement only, nothing is changed)."),
        )
        if result is None:
            return
        head = [f"**🪜 Trailing stop after TP1** — net of {result['fee_pct']}% fee per trade, {result['slip_pct']}% slippage "
                f"on trailing fills, early window = oldest {result['train_fraction']:.0%} of the bars, late = the rest"]
        for c in result["bar_coverage"]:
            if c["got"] < c["requested"]:
                head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        lines = head + _trailsim_lines(result)
        if not result["results"]:
            lines.append("No pair/timeframe produced a result — see the reasons above.")
        lines.append("\nNothing was applied. A trail has to be amended on the exchange after every bar and holds trades longer — "
                     "re-run on live trades before building it.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"trailsim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


_CONF_VERDICT = {"helps": "✅", "hurts": "❌", "mixed": "🟨", "too_few": "⬜"}


def _confsim_lines(result: dict) -> list:
    """Discord text of confsim.run_confsim(): per delay one line per entry rule (pooled over pairs)."""
    lines = []
    for delay, d in result["data"].items():
        chk = d["check"]
        warn = ""
        if chk["replayed"] and chk["same_exit"] < chk["replayed"]:
            warn = f" ⚠️ replay reproduces the stored exit on {chk['same_exit']}/{chk['replayed']} trades"
        lines.append(f"\n**Wait {delay}** — {d['n_trades']} replayed trades ({d['n_events']} independent events), "
                     f"baseline net {d['baseline']['total']:+.2f}%, avg {d['baseline']['avg']:+.3f}%{warn}")
        drops = {k: v for k, v in d["dropped"].items() if v}
        if drops:
            lines.append("   not replayable: " + ", ".join(f"{k} {v}" for k, v in drops.items()))
        if not d["n_trades"]:
            continue
        for v in d["variants"]:
            lo, hi = v["ci90"]
            lines.append(
                f"• {v['name']}: {v['effect']:+.2f}% (skipped {v['skipped']}, filter {v['filter_gain']:+.2f}%, "
                f"later entry {v['entry_shift']:+.2f}%) 90% [{lo:+.1f}, {hi:+.1f}]"
                f"  [early {v['d_early']:+.2f}% | late {v['d_late']:+.2f}%] {_CONF_VERDICT[v['verdict']]}")
        if d["consistent"]:
            lines.append("   ✅ helps on every pair with 5+ trades: " + ", ".join(d["consistent"]))
    return lines


@core.bot.command(name="confsim", aliases=["confirmsim"])
async def confsim_cmd(ctx, *args):
    """
    Would waiting for the live bar before entering beat entering at the signal bar's close? MEASUREMENT ONLY -
    nothing is applied. The pair's taken trades (current filter set) are replayed on the stored 1m / 5m / 15m
    candles: once entering at the signal close, once after a wait at the price of that moment, with the same
    absolute SL / TP, under rules such as "skip if price already drifted against the entry by 0.25 of the stop
    distance" or "enter only if price is in favour". Trades are pooled over pairs; the 90% interval resamples
    independent events. ✅ needs a gain in BOTH halves and an interval above zero; below 30 events no verdict (⬜).
    Only trades inside the stored candle window can be replayed (1m ~ a month, 5m ~ 6 weeks, 15m ~ 4 months),
    so re-run it every few weeks as data accumulates.

    Usage: !confsim [pair] [tf] [bars] [delay=1m,5m,15m]
      !confsim                 - every pair and timeframe, all three waits
      !confsim ETH/USDT 1h     - one pair and timeframe
      !confsim delay=15m       - only the 15-minute wait
    Shares the one-at-a-time simulation slot with !autopsy / !tp1sim / !htfsim / !trailsim / !filtersim / !indoptim.
    """
    import confsim
    ticker = tf = ""
    num_bars = 9900
    delays = list(confsim.DEFAULT_DELAYS)
    for a in args:
        if a.lower().startswith("delay="):
            try:
                delays = confsim.parse_delays(a.split("=", 1)[1])
            except ValueError as e:
                await ctx.send(f"❌ {e}")
                return
        elif a.upper() in TICKERS:
            ticker = a.upper()
        elif a.lower() in TIMEFRAMES:
            tf = a.lower()
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, timeframe, bar count or `delay=1m,5m,15m`.")
            return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)

    try:
        result = await _run_sim_job(
            ctx, "confsim", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "delays": delays},
            lambda progress: confsim.run_confsim(exchange, scope_tickers, scope_tfs, num_bars, progress=progress,
                                                 delays=delays),
            intro=(f"⏳ Entry-confirmation check: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), waits {', '.join(delays)} "
                   f"(measurement only, nothing is changed)."),
        )
        if result is None:
            return
        head = [f"**⏱️ Entry confirmation on the live bar** — net of {result['fee_pct']}% fee per trade, "
                f"{result['n_taken']} taken trades, {result['n_tests']} rules tried (about 1 in 10 looks good by chance)"]
        for c in result["bar_coverage"]:
            if c["got"] < c["requested"]:
                head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        lines = head + _confsim_lines(result)
        if not result["data"]:
            lines.append("No wait produced a result — see the reasons above.")
        lines.append("\nNothing was applied. Positive numbers here come from a few dozen trades — wait for ⬜ to turn into ✅ "
                     "before building anything.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"confsim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


def _testnet_schedule_text() -> str:
    on = [w for w, f in zip(_cfg.TESTNET_WEEKDAYS, _cfg.TESTNET_DAYS) if f]
    days = "every day" if len(on) == 7 else (", ".join(on) if on else "no day (nothing new opens)")
    return f"Schedule (UTC days): {days} · NYSE holidays {'skipped' if _cfg.TESTNET_SKIP_HOLIDAYS else 'traded'}"


def _scan_schedule_text() -> str:
    on = [w for w, f in zip(_cfg.TESTNET_WEEKDAYS, _cfg.SCAN_DAYS) if f]
    days = "every day" if len(on) == 7 else (", ".join(on) if on else "no day (no new signals at all)")
    return f"Signal scan schedule (UTC days): {days} · NYSE holidays {'skipped' if _cfg.SCAN_SKIP_HOLIDAYS else 'scanned'}"


@core.bot.command(name="schedule", aliases=["scanschedule"])
async def schedule_cmd(ctx, *args):
    """
    When the bot looks for NEW signals. On an unticked UTC weekday (or a NYSE holiday, if skipped) no new signal
    opens and no shadow record is captured; open trades are still managed. Default: every day, holidays scanned.

    Usage: !schedule                      - show the current schedule
           !schedule days mon,tue,wed     - scan only on these weekdays; `all` = every day
           !schedule holidays on|off      - on = skip NYSE holidays
    """
    import re
    import market_hours
    sub = args[0].lower() if args else ""
    if sub == "days":
        names = [w.lower() for w in _cfg.TESTNET_WEEKDAYS]
        raw = [x for x in re.split(r"[,\s]+", " ".join(args[1:]).lower()) if x]
        if raw == ["all"]:
            flags = [True] * 7
        elif raw and all(x[:3] in names for x in raw):
            flags = [n in {x[:3] for x in raw} for n in names]
        else:
            await ctx.send("❌ Usage: `!schedule days mon,tue,wed,thu,fri` or `!schedule days all` (UTC weekdays).")
            return
        _cfg.SCAN_DAYS[:] = flags
    elif sub == "holidays":
        if len(args) < 2 or args[1].lower() not in ("on", "off"):
            await ctx.send("❌ Usage: `!schedule holidays on|off`")
            return
        _cfg.SCAN_SKIP_HOLIDAYS = args[1].lower() == "on"
    elif sub:
        await ctx.send("❌ Usage: `!schedule`, `!schedule days <mon,tue,...|all>` or `!schedule holidays <on|off>`")
        return
    if sub:
        _cfg.save_scan_schedule()
    now_off = market_hours.schedule_block_reason(_cfg.SCAN_DAYS, _cfg.SCAN_SKIP_HOLIDAYS)
    await ctx.send("🗓️ " + _scan_schedule_text() + (f"\n⏸ Paused right now: {now_off}" if now_off else ""))


@core.bot.command(name="testnet")
async def testnet_cmd(ctx, *args):
    """
    Gate.io TESTNET mirror of the A-/U-track trades (demo money; see testnet_trader.py). The same switch and
    per-pair margins as in the web (header switch + Testnet tab). The leverage is always the signal's recommended one.

    Usage: !testnet                 - status, margins per pair, totals, stop-on-exchange check of open trades
           !testnet on | off        - the switch (off stops NEW testnet trades; open ones are still managed)
           !testnet pair ETH 500    - margin per trade for a pair in USDT (1..100000); 0 = this pair is not traded
           !testnet days mon,tue,wed - weekdays (UTC) on which NEW trades may open; `all` = every day
           !testnet holidays on|off - skip NEW trades on NYSE holidays
           !testnet test            - checks the keys and shows the testnet balance, places no order
    """
    import testnet_trader
    from web_api import broadcast_event
    sub = (args[0].lower() if args else "status")
    try:
        if sub in ("on", "off"):
            if sub == "on" and not testnet_trader.has_keys():
                await ctx.send(f"❌ {testnet_trader.ENV_KEY} / {testnet_trader.ENV_SECRET} are not set in the container environment.")
                return
            _cfg.TESTNET_TRADING_ENABLED = (sub == "on")
            _cfg.save_testnet_trading(_cfg.TESTNET_TRADING_ENABLED)
            await broadcast_event({"type": "config_changed", "key": "testnet_trading", "value": {"enabled": _cfg.TESTNET_TRADING_ENABLED}})
            await ctx.send(f"🧪 Testnet trading **{sub.upper()}**.")
            return
        if sub == "pair":
            raw = (args[1] if len(args) > 1 else "").upper()
            ticker = next((t for t in _cfg.TICKERS if t.upper() == raw or t.upper().split("/")[0] == raw), None)
            try:
                v = float(args[2])
            except (IndexError, ValueError):
                v = None
            if ticker is None or v is None or not (v == 0 or _cfg.TESTNET_MARGIN_MIN <= v <= _cfg.TESTNET_MARGIN_MAX):
                await ctx.send("❌ Usage: `!testnet pair ETH 500` (USDT margin per trade, 1..100000; 0 = not traded). "
                               f"Pairs: {', '.join(_cfg.TICKERS)}")
                return
            _cfg.TESTNET_PAIRS[ticker] = v
            _cfg.save_testnet_trading(_cfg.TESTNET_TRADING_ENABLED)
            await broadcast_event({"type": "config_changed", "key": "testnet_pair", "value": {"ticker": ticker, "margin_usdt": v}})
            await ctx.send(f"🧪 {ticker}: " + (f"margin **{v:g} USDT** per trade." if v else "**not traded** (margin 0)."))
            return
        if sub in ("days", "holidays"):
            if sub == "days":
                names = [w.lower() for w in _cfg.TESTNET_WEEKDAYS]
                raw = [x for x in re.split(r"[,\s]+", " ".join(args[1:]).lower()) if x]
                if raw == ["all"]:
                    flags = [True] * 7
                elif raw and all(x[:3] in names for x in raw):
                    flags = [n in {x[:3] for x in raw} for n in names]
                else:
                    await ctx.send("❌ Usage: `!testnet days mon,tue,wed,thu,fri` or `!testnet days all` (UTC weekdays).")
                    return
                _cfg.TESTNET_DAYS[:] = flags
            else:
                if len(args) < 2 or args[1].lower() not in ("on", "off"):
                    await ctx.send("❌ Usage: `!testnet holidays on|off`")
                    return
                _cfg.TESTNET_SKIP_HOLIDAYS = args[1].lower() == "on"
            _cfg.save_testnet_trading(_cfg.TESTNET_TRADING_ENABLED)
            await broadcast_event({"type": "config_changed", "key": "testnet_schedule", "value": testnet_trader.status()["schedule"]})
            await ctx.send("🧪 " + _testnet_schedule_text())
            return
        if sub == "test":
            r = await testnet_trader.test_connection()
            if r.get("ok"):
                b = r["balance_usdt"]
                await ctx.send(f"✅ Testnet connection OK ({r['endpoint']}). Balance: free {b['free']} / total {b['total']} USDT.")
            else:
                await ctx.send(f"❌ Testnet check failed: {r.get('error')}")
            return
        st = testnet_trader.status()
        sm = st["summary"]
        wr = "—" if sm["win_rate"] is None else f"{sm['win_rate']:.0%}"
        pairs = " · ".join(f"{p['ticker'].split('/')[0]} " + (f"{p['margin_usdt']:g} USDT" if p["margin_usdt"] else "off")
                           for p in st["pairs"])
        lines = [f"🧪 **Testnet trading: {'ON' if st['enabled'] else 'OFF'}** | keys {'set' if st['has_keys'] else 'NOT set'}",
                 f"Margin per trade: {pairs}",
                 _testnet_schedule_text(),
                 f"Closed {sm['closed']} · open {sm['open']} · win rate {wr} · PnL {sm['pnl_usdt']:+.2f} USDT · fees {sm['fees_usdt']:.2f} USDT"]
        for o in await testnet_trader.live_check():
            stop = {True: "✅ on the exchange", False: "❌ NOT on the exchange", None: "❓ could not check"}[o["stop_on_exchange"]]
            held = "?" if o["held"] is None else f"{o['held']:g}"
            lines.append(f"• {o['ticker']} {o['tf']} {o['track'].upper()} {o['side']}: {held} contracts, stop {o['sl']} {stop}")
        await ctx.send("\n".join(lines))
    except Exception as e:
        logger.error(f"testnet command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


_SCALP_VERDICT = {"holds": "✅ holds", "fails": "❌ fails", "mixed": "🟨 mixed", "thin": "⬜ too few trades"}


def _scalp_exit(sl_atr, tp_atr, tp_r=None) -> str:
    if tp_r is not None:
        return f"stop = the range side, target {tp_r}R"
    if sl_atr is None:
        return f"stop = the swept extreme, target {tp_atr} ATR"
    return f"stop {sl_atr} ATR, target = the mean" if tp_atr is None else f"stop {sl_atr}/target {tp_atr} ATR"


def _scalpsim_lines(result: dict) -> list:
    """Discord text of scalpsim.run_scalpsim(): per pair/timeframe one line per variant x exit preset."""
    lines = []
    for ticker, per_tf in result["results"].items():
        for tf, r in per_tf.items():
            ratio = f", cost = {r['cost_to_atr']:.2f}× ATR" if r.get("cost_to_atr") is not None else ""
            lines.append(f"\n**{ticker} {tf}** — {r['bars']} bars, median ATR {r['atr_pct']:.3f}% of price, "
                         f"round-trip cost {r['cost_pct']:.3f}%{ratio}")
            for row in r["rows"]:
                tot, ea, la = row["total"], row["early"], row["late"]
                lines.append(
                    f"• {row['variant']} {_scalp_exit(row['sl_atr'], row['tp_atr'], row.get('tp_r'))}: n={tot['n']}, win {tot['win_rate']:.0%}, "
                    f"gross {tot['gross_avg']:+.3f}% → net {tot['avg']:+.3f}%/trade, total {tot['total']:+.1f}%  "
                    f"[early {ea['total']:+.1f}% n={ea['n']} | late {la['total']:+.1f}% n={la['n']}] {_SCALP_VERDICT[row['verdict']]}")
    cons = result.get("consistent") or []
    if cons:
        lines.append("\n🔗 **Holds on every pair of the same timeframe (both windows, net of costs):**")
        for c in cons:
            lines.append(f"✅ {c['tf']}: {c['variant']} {_scalp_exit(c['sl_atr'], c['tp_atr'], c.get('tp_r'))} ({', '.join(c['pairs'])})")
    else:
        lines.append("\nNo variant is profitable net of costs in both windows on every pair of a timeframe.")
    return lines


@core.bot.command(name="scalpsim", aliases=["scalpcheck"])
async def scalpsim_cmd(ctx, *args):
    """
    Does a scalping-timeframe entry logic earn money AFTER fees and slippage? MEASUREMENT ONLY - nothing
    is applied and no signal is produced for the live bot.
    Two families of entry ideas on 5m/15m candles of every tracked pair. family=revert (default, v5.20.0):
    fades in a flat market with the target at the mean - VWAP +-2 sigma band, range-extreme sweep, RSI(5)
    extreme beyond the Bollinger band - x three stop sizes. family=trend (measured in v5.19.0, nothing held):
    VWAP pullback, EMA20 pullback, range break x three stop/target presets in ATR multiples.
    family=sweep (v5.22.0): liquidity sweep of the 30-bar high/low with a reclaim (sweep_reclaim) or with a
    fair-value gap after it (sweep_fvg); stop behind the swept extreme, target 1.5/2/2.5 ATR.
    family=session: opening-range breakout after the NYSE open (first 15 min, DST and holidays respected,
    one trade a day), stop at the other side of the range, target 1R/1.5R/2R. family=all runs everything.
    `maker` = best case for limit-order trading: 0.03% round-trip fee and no slippage. It assumes every
    limit order fills at the exact price, which real limit orders do not - an upper bound, not a forecast.
    Not testable here: order book / tape ideas, OI squeezes, macro-event trading (no historical data stored).
    Entry at the open of the bar after the signal, one position at a time, stop wins a bar that contains both levels, time stop after 30 bars.
    Net PnL is compared in the older 60% and the newest 40% of the bars; a row is ✅ only if it is
    positive in BOTH windows with enough trades in each. The last lines list what holds on every pair.

    Usage: !scalpsim [pair] [tf] [bars] [fee=0.10] [slip=0.01] [family=revert|trend|sweep|session|all] [maker]
      !scalpsim                  - every pair, 5m and 15m, 9900 bars, mean-reversion family
      !scalpsim family=trend     - the earlier trend/pullback ideas
      !scalpsim ETH/USDT 5m      - one pair and timeframe (1m / 5m / 15m)
      !scalpsim fee=0.06         - a different round-trip fee in % (default is the other simulators' 0.10)
    Gate serves ~10000 bars back: ~35 days of 5m, ~104 days of 15m. Dozens of rows are tested, so a few look
    good by chance - forward-test before building anything. Shares the one-at-a-time simulation slot.
    """
    import scalpsim
    ticker = ""
    tfs = []
    num_bars = 9900
    fee = slip = None
    family = scalpsim.DEFAULT_FAMILY
    maker = False
    for a in args:
        al = a.lower()
        try:
            if al == "maker":
                maker = True
            elif al.startswith("family="):
                family = al.split("=", 1)[1]
                if family not in scalpsim.FAMILIES:
                    await ctx.send(f"❌ family must be one of {', '.join(scalpsim.FAMILIES)}.")
                    return
            elif al.startswith("fee="):
                fee = float(al.split("=", 1)[1])
            elif al.startswith("slip="):
                slip = float(al.split("=", 1)[1])
            elif a.upper() in TICKERS:
                ticker = a.upper()
            elif al in scalpsim.ALLOWED_TIMEFRAMES:
                tfs.append(al)
            elif a.isdigit():
                num_bars = _clamp_bars(int(a))
            else:
                await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, 1m/5m/15m, a bar count, `fee=` or `slip=`.")
                return
        except ValueError:
            await ctx.send(f"❌ `{a}` is not a number.")
            return
    if (fee is not None and not 0 <= fee <= 2) or (slip is not None and not 0 <= slip <= 1):
        await ctx.send("❌ fee must be 0..2 (% round trip) and slip 0..1 (% per side).")
        return

    if maker:
        fee = scalpsim.MAKER_FEE_PCT if fee is None else fee
        slip = 0.0 if slip is None else slip
    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = tfs or list(scalpsim.SCALP_TIMEFRAMES)

    try:
        result = await _run_sim_job(
            ctx, "scalpsim", {"ticker": ticker or None, "tf": ",".join(scope_tfs), "num_bars": num_bars, "fee": fee, "slip": slip, "family": family},
            lambda progress: scalpsim.run_scalpsim(exchange, scope_tickers, scope_tfs, num_bars, progress=progress,
                                                   fee_pct=fee, slip_pct=slip, family=family),
            intro=(f"⏳ Scalping check ({family}): {len(scope_tickers)} pair(s) × {', '.join(scope_tfs)}, {num_bars} bars "
                   f"(measurement only, nothing is changed)."),
        )
        if result is None:
            return
        head = [f"**⚡ Scalping check ({result['family']})** — fee {result['fee_pct']}% round trip + slippage {result['slip_pct']}% per side, "
                f"early window = oldest {result['train_fraction']:.0%} of the bars, late = the rest"]
        for c in result["bar_coverage"]:
            if c["got"] < c["requested"]:
                head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        if result["fee_pct"] + 2 * result["slip_pct"] <= 0.07:
            head.append("⚠️ Low-cost assumption: every entry and exit is modelled as a limit order filled at the exact price. "
                        "Real limit orders miss fills (mostly the winners) and may be queued behind others — read this as an upper bound.")
        lines = head + _scalpsim_lines(result)
        if not result["results"]:
            lines.append("No pair/timeframe produced a result — see the reasons above.")
        lines.append("\nNothing was applied. Many rows are tested, so a few look good by chance — forward-test before building anything.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"scalpsim command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


_WF_VERDICT = {
    "robust": "✅ robust", "stable": "🟦 stable (nothing to re-tune)", "not_robust": "❌ not robust",
    "inconclusive": "🟨 inconclusive", "no_data": "⬜ no data",
}


def _wf_stat(label: str, st: dict) -> str:
    return f"{label} n={st['n']} total={st['total']:+.1f}%"


def _wf_audit_line(name: str, w: dict) -> str:
    icon = {"holding": "✅", "worse": "❌", "no_difference": "➖", "too_early": "⏳"}.get(w["status"], "")
    g = w["gain"]
    return (f"   {icon} {name}: {_wf_stat('pinned', w['pinned'])} vs {_wf_stat('before', w['reference'])} "
            f"→ {g['gain']:+.2f}% (noise {g['noise']:.2f}%) — {w['status'].replace('_', ' ')}")


def _walkfwd_lines(result: dict) -> list:
    lines = []
    for ticker, per_tf in result["results"].items():
        for tf, r in per_tf.items():
            wf = r["walk_forward"]
            agg, stab = wf["aggregate"], wf["stability"]
            pin = " (pinned)" if r["current_pinned"] else ""
            lines.append(f"**{ticker} {tf}** {_WF_VERDICT.get(wf['verdict'], wf['verdict'])} — {wf['reason']}")
            lines.append(f"   current{pin}: {_fmt_filter_set(r['current'])}")
            lines.append("   out-of-sample, all folds: "
                         f"{_wf_stat('re-tuned', agg['policy'])} | {_wf_stat('current', agg['current'])} | "
                         f"{_wf_stat('all on', agg['all_on'])} | {_wf_stat('all off', agg['all_off'])}")
            if agg["folds_switched"]:
                lines.append(f"   switched in {agg['folds_switched']}/{agg['folds']} folds: it saw "
                             f"{agg['in_sample_gain']:+.1f}% in training, got {agg['out_of_sample_gain']:+.1f}% on the next block")
            if stab["folds_scored"]:
                lines.append(f"   stability: {stab['distinct_picks']} distinct pick(s) in {stab['folds_scored']} folds; "
                             f"most common ({int(stab['modal_share'] * 100)}%): {_fmt_filter_set(stab['modal_pick'])}")
            thin = [i + 1 for i, f in enumerate(wf["folds"]) if f["thin"]]
            if thin:
                lines.append(f"   ⚠️ thin test block(s): {', '.join(map(str, thin))} (fewer than {_cfg.AUTOTUNE_MIN_TEST_TRADES} trades)")
            audit = r.get("audit")
            if audit:
                kind = "set before the pin" if audit["reference_kind"] == "previous pin" else "global toggles"
                lines.append(f"   📌 pinned-set audit vs {kind}:")
                if audit.get("since_pin"):
                    lines.append(_wf_audit_line("since it was pinned", audit["since_pin"]))
                lines.append(_wf_audit_line(f"newest {int(_cfg.WALKFWD_RECENT_FRACTION * 100)}% of bars", audit["recent"]))
            if r["current_pinned"]:
                lines.append("   (the current set was itself tuned on this history, so its numbers here are optimistic)")
    return lines


@core.bot.command(name="walkfwd", aliases=["walkforward", "wf"])
async def walkfwd_cmd(ctx, *args):
    """
    Rolling walk-forward check of the filter auto-tuner + audit of pinned filter sets.
    `!autofilter` confirms its pick on ONE out-of-sample window; this cuts the history into
    several expanding-train / rolling-test folds, applies the tuner's rule to each training
    part only and trades the set it would have chosen on the next block it has never seen.
    Summed over the folds that is the out-of-sample value of re-tuning, compared with keeping
    the current set, everything on and everything off - plus how stable the choice is from
    fold to fold. Pinned sets are also compared with the set they replaced on the bars after
    they were pinned. Dry run: nothing is applied or written.

    Usage: !walkfwd [pair] [tf] [bars] [folds=N]    (default 6000 bars, 4 folds)
    """
    ticker = tf = ""
    num_bars = 6000
    folds = None
    for a in args:
        if a.lower().startswith("folds="):
            try:
                folds = max(2, min(12, int(a.split("=", 1)[1])))
            except ValueError:
                await ctx.send(f"❌ `{a}` — use `folds=<number>`.")
                return
        elif a.upper() in TICKERS:
            ticker = a.upper()
        elif a.lower() in TIMEFRAMES:
            tf = a.lower()
        elif a.isdigit():
            num_bars = _clamp_bars(int(a))
        else:
            await ctx.send(f"❌ Don't know `{a}` — expected a tracked pair, timeframe, bar count or `folds=N`.")
            return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Not connected to the exchange yet.")
        return
    scope_tickers = [ticker] if ticker else list(TICKERS)
    scope_tfs = [tf] if tf else list(TIMEFRAMES)

    try:
        import walk_forward
        result = await _run_sim_job(
            ctx, "walkfwd", {"ticker": ticker or None, "tf": tf or None, "num_bars": num_bars, "folds": folds},
            lambda progress: walk_forward.run_walk_forward(exchange, scope_tickers, scope_tfs, num_bars,
                                                           progress=progress, folds=folds),
            intro=(f"⏳ Walk-forward check: {len(scope_tickers)} pair(s) × {len(scope_tfs)} tf(s), {num_bars} bars each "
                   f"(dry run, nothing is changed). This takes a while."),
        )
        if result is None:
            return
        head = [f"**🔁 Walk-forward check** — {result['folds']} test folds after the first "
                f"{int(result['initial_fraction'] * 100)}% of the history, net of {result['fee_pct']}% fee per trade\n"]
        for c in result["bar_coverage"]:
            if c["got"] < c["requested"]:
                head.append(f"⚠️ {c['ticker']} {c['tf']}: requested {c['requested']} bars, got {c['got']}")
        for sk in result.get("skipped", []):
            head.append(f"❌ {sk['ticker']} {sk['tf']}: skipped — {sk['reason']}")
        lines = head + _walkfwd_lines(result)
        if not result["results"]:
            lines.append("No pair/timeframe produced a result — see the reasons above (the exchange may not serve that many bars; try fewer).")
        lines.append("\nPnL = unlevered % moves of simulated trades. ✅ robust means re-tuning kept its edge on data it never saw; "
                     "❌ means the in-sample gains did not carry over - keep the current sets and re-check after more bars.")
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"walkfwd command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")


@core.bot.command(name="filterstats", aliases=["fstats"])
async def filterstats_cmd(ctx, arg1: str = "", arg2: str = ""):
    """
    Live entry-filter funnel (filter_stats.py): for every raw A/U trigger that
    fired while its track was free, which enabled filters rejected it. Counting
    only - nothing here changes entries.

    Usage: !filterstats                 - all tracked pairs and timeframes
           !filterstats ETH/USDT [tf]   - one pair (and optionally one timeframe)
           !filterstats reset           - start the counters over (do this after
                                          changing filters/thresholds)
    """
    try:
        if arg1.lower() == "reset":
            filter_stats.reset()
            await ctx.send("🧮 Filter counters reset.")
            return

        ticker = arg1.upper() if arg1 else None
        tf = arg2.lower() if arg2 else None
        if ticker and ticker not in TICKERS:
            await ctx.send(f"❌ `{ticker}` is not a tracked pair.")
            return
        if tf and tf not in TIMEFRAMES:
            await ctx.send(f"❌ `{tf}` is not a tracked timeframe.")
            return

        agg = filter_stats.aggregate(ticker, tf)
        scope = (ticker or "all pairs") + (f" {tf}" if tf else "")
        lines = [f"**🧮 Filter funnel (live)** — {scope}, since {str(agg['since'])[:16].replace('T', ' ')} UTC\n"]
        for key in filter_stats.TRACK_SIDES:
            lines.extend(_fmt_funnel_cell(key, agg["cells"][key]))
        lines.append(
            "\n`passed` is counted before entry switches / shock guard / R:R and SL checks, so it is not the number "
            "of trades opened. `ONLY this filter` = signals that would come back if just that filter were off. "
            "Backtest the same question with `!filtersim`."
        )
        await _send_chunked(ctx, "\n".join(lines))
    except Exception as e:
        logger.error(f"filterstats command error: {e}", exc_info=True)
        await ctx.send(f"❌ Error: {e}")

@core.bot.command(name="tp")
async def tp_cmd(ctx, ticker: str = "BTC/USDT", tf: str = "1h", side: str = "long"):
    side = side.lower()
    if side not in ("long", "short"):
        await ctx.send("Side must be `long` or `short`")
        return

    ticker = ticker.upper()
    tf = tf.lower()

    if tf not in TIMEFRAMES:
        await ctx.send(f"❌ Unknown timeframe. Available: {', '.join(TIMEFRAMES)}")
        return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Exchange not initialized")
        return

    # 🆕 FIX: Use lock during sim
    async with _cmd_lock(ticker, tf):
        try:
            bars = await asyncio.to_thread(exchange.fetch_ohlcv, ticker, tf, limit=100)
            df = parse_ohlcv(bars)
            if not validate_dataframe(df, 50):
                await ctx.send("❌ Not enough data")
                return

            # Use the real current price via fetch_ticker (not iloc[-2]),
            # otherwise on 1h the bot could show a price up to 59 minutes stale.
            # Indicators (ATR, FRAMA) are still computed from closed bars
            # (iloc[-2]) as usual.
            try:
                ticker_data = await asyncio.to_thread(exchange.fetch_ticker, ticker)
                last_close = float(
                    ticker_data.get("close") or      # ← prefer close (consistent with the bot)
                    ticker_data.get("last") or
                    ticker_data.get("bid") or
                    df["close"].iloc[-2]             # fallback to the closed bar
                )
            except Exception:
                last_close = float(df["close"].iloc[-2])  # fallback to the closed bar

            atr14 = calculate_atr(df, ATR_PERIOD)
            fs, fu, fl, fdir = calculate_frama(df, _cfg.FRAMA_LEN, _cfg.FRAMA_MULT)
            idx = len(df) - 2
            sl, sl_desc = calculate_adaptive_sl(last_close, side, ticker, tf, fs, fu, fl, atr14, idx)
            tp1, tp2, tp_desc = calculate_combined_tp(ticker, tf, side, last_close, sl, df, idx, atr14)
            stats = get_signal_stats(ticker, tf, side)
            risk = abs(last_close - sl)
            rr = round(abs(tp2 - last_close) / max(risk, 1e-8), 2)
            tp1_pct = abs(tp1 - last_close) / last_close * 100
            tp2_pct = abs(tp2 - last_close) / last_close * 100

            lines = [f"**📊 Adaptive TP Preview — `{ticker}` `{tf}` {side.upper()}:**"]
            lines.append(f"• Current price: **${format_price(last_close)}**")
            lines.append(f"• Stop Loss: **${format_price(sl)}** ({sl_desc})")
            lines.append(f"• 🎯 TP1 (50%): **${format_price(tp1)}** (+{tp1_pct:.2f}%)")
            lines.append(f"• 🏁 TP2 (100%): **${format_price(tp2)}** (+{tp2_pct:.2f}%)")
            lines.append(f"• Risk/Reward: **1:{rr}**")
            if stats["count"] >= 5:
                lines.append(f"• Based on **{stats['count']}** historical signals")
                lines.append(f"• Avg MFE: **{stats['avg_mfe']:.2f}%** | Best: **{stats['best']:.2f}%**")
            else:
                lines.append(f"• ⚠️ Only **{stats['count']}** signals in history — using fallback R:R 2.0")
            msg = "\n".join(lines)
            while msg:
                chunk = msg[:1900]
                if len(msg) > 1900:
                    chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
                await ctx.send(chunk)
                msg = msg[len(chunk):].lstrip("\n")
        except Exception as e:
            logger.error(f"TP command error: {e}", exc_info=True)
            await ctx.send(f"❌ Error: {e}")


@core.bot.command(name="chart")
async def chart_cmd(ctx, pair: str = "BTC", tf: str = "1h", limit: int = 50):
    """
    !chart [PAIR] [TIMEFRAME] [LIMIT]
    Examples:
      !chart          → BTC/USDT 1h 50 candles
      !chart ETH      → ETH/USDT 1h 50 candles
      !chart BTC 4h   → BTC/USDT 4h 50 candles
      !chart BTC 1h 100
    """
    pair = pair.upper()
    if "/" not in pair:
        pair = pair + "/USDT"
    tf = tf.lower()

    if tf not in TIMEFRAMES:
        await ctx.send(f"❌ Unknown timeframe. Available: {', '.join(TIMEFRAMES)}")
        return

    limit = max(20, min(200, limit))

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Exchange not initialized")
        return

    msg = await ctx.send(f"📊 Generating chart `{pair}` `{tf}` ({limit} bars)...")

    try:
        from chart import generate_chart

        # Snapshot of the active trade, if any
        state_snapshot = None
        pair_state = core.state.get(pair, {})
        for _tf_key, st in pair_state.items():
            if _tf_key == tf:
                a_trade = st.get("a_active_trade")
                u_trade = st.get("u_active_trade")
                active = a_trade or u_trade or st.get("active_trade")
                if active:
                    # 🆕 FIX: used to pass a positional "bar_opened" index computed
                    # on the signal's df — but !chart builds its own df with a
                    # separate fetch (possibly days later), and the indices
                    # didn't line up, so the marker landed on an arbitrary spot.
                    # Now we pass the entry bar's real timestamp, and chart.py
                    # locates the right bar in its own df itself.
                    state_snapshot = {
                        "entry": active.get("entry"),
                        "tp":    active.get("tp"),
                        "tp1":   active.get("tp1"),
                        "tp1_hit": active.get("tp1_hit", False),
                        "sl":    active.get("sl"),
                        "side":  active.get("side"),
                        "entry_time_ms": active.get("bar_opened_time"),
                    }
                break

        buf = await generate_chart(
            exchange=exchange,
            symbol=pair,
            timeframe=tf,
            limit=limit,
            state_snapshot=state_snapshot,
        )

        await msg.delete()
        has_trade = state_snapshot is not None
        trade_note = f" | 🎯 Active {state_snapshot['side'].upper()} @ ${format_price(state_snapshot['entry'])}" if has_trade else ""
        await ctx.send(
            content=f"📊 **{pair}** `{tf}` · {limit} bars{trade_note}",
            file=discord.File(buf, filename=f"{pair.replace('/', '')}_{tf}.png")
        )

    except Exception as e:
        logger.error(f"Chart command error: {e}", exc_info=True)
        await msg.edit(content=f"❌ Chart error: `{e}`")

@core.bot.command(name="debug")
async def debug_cmd(ctx):
    lines = ["**🔍 Debug Information:**"]
    lines.append(f"• Total scans: **{core.scan_stats['total_scans']}**")
    lines.append(f"• Signals generated: **{core.scan_stats['signals_generated']}**")
    lines.append(f"• Last scan: {core.scan_stats['last_scan_time'] or 'never'}")

    history = load_signals_history()
    total_sigs = sum(len(history[t][tf].get(s, [])) for t in history for tf in history[t] for s in ("long", "short"))
    total_closed = sum(1 for t in history for tf in history[t] for s in ("long", "short")
                       for r in history[t][tf].get(s, []) if r["exit_type"] not in ("open", "unfilled"))

    lines.append(f"• Signal history: **{total_sigs}** records ({total_closed} closed)")
    lines.append(f"• History database: **{'Yes' if os.path.exists(storage.DB_FILE) else 'No'}**")

    # 🆕 FIX: used to read the legacy "active_trade" key, which only !forcerun
    # still sets — real A/U trades were never counted (always showed 0).
    active_count = sum(
        1 for t in list(TICKERS) for tf in TIMEFRAMES for tr in _cfg.TRACKS
        if core.state.get(t, {}).get(tf, {}).get(f"{tr}_active_trade")
    )
    lines.append(f"• Active trades: **{active_count}**")

    # Volume overview
    exchange = core._exchange_ref
    lines.append("\n**📊 Volume Overview:**")
    if exchange is None:
        lines.append("• Exchange not initialized")
    else:
        for ticker in list(TICKERS):
            for tf in TIMEFRAMES:
                try:
                    bars = await safe_fetch_ohlcv(exchange, ticker, tf, limit=50)
                    if bars and len(bars) >= 25:
                        df_d = parse_ohlcv(bars)
                        vol_data = volume_flow_signal_v3(df_d.iloc[:-1])  # closed bars only
                        vol_flow = vol_data["flow"]
                        vol_emoji = "🟢" if vol_flow == "inflow" else "🔴" if vol_flow == "outflow" else "⚪"
                        lines.append(f"• `{ticker}` `{tf}`: {vol_emoji} {_flow_label(vol_flow)} RV:{vol_data['rel_vol']:.1f}x")
                except Exception:
                    pass

    msg = "\n".join(lines)
    while msg:
        chunk = msg[:1900]
        if len(msg) > 1900:
            chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
        await ctx.send(chunk)
        msg = msg[len(chunk):].lstrip("\n")

@core.bot.command(name="reset")
async def reset_cmd(ctx, confirm: str = ""):
    if confirm.lower() != "yes":
        await ctx.send(
            "⚠️ This will DELETE all signal history and trade data!\n"
            "To confirm, type: `!reset yes`"
        )
        return

    # BUGFIX BUG-CR003: stop the scanner before the backtest to rule out a race
    # condition — two sources writing to signals_history.json at the same time.
    scanner_was_running = core.market_scanner.is_running()
    if scanner_was_running:
        # 🆕 FIX: stop() is graceful and a scan can outlast the old fixed 1 s
        # sleep — the race this block was written to prevent (scanner writing
        # history while we delete it) was still possible. Wait for the loop to
        # really finish; if it can't, delete nothing and let it resume.
        if not await _stop_scanner_and_wait():
            _t = asyncio.create_task(_resume_scanner_when_stopped())
            _bg_tasks.add(_t)
            _t.add_done_callback(_bg_tasks.discard)
            await ctx.send("❌ The scanner is still mid-scan after 10 minutes — nothing was deleted. It will resume on its own; try `!reset` again later.")
            return

    reset_backup_id = history_backup.safe_pre_backup("pre-reset", "before !reset yes")
    await ctx.send(f"💾 Safety backup of the history: `{reset_backup_id}` (`!restore {reset_backup_id}`)."
                   if reset_backup_id else "⚠️ The safety backup of the history could NOT be written — continuing as confirmed.")

    storage.clear_history()
    clear_history_cache()

    # BUGFIX BUG-HI002: previously only trade_history/active_trade/bars_in_trade
    # were reset. NOT reset: a_active_trade, u_active_trade, a_in_long/a_in_short,
    # u_in_long/u_in_short, a_bars_in_trade, u_bars_in_trade, last_*_bar,
    # *_last_closure_notified.
    # The tracks stayed frozen after !reset. Now it's a full reset via make_state().
    for ticker in list(TICKERS):
        for tf in TIMEFRAMES:
            core.state.setdefault(ticker, {})[tf] = make_state()

    # 🆕 FIX: Clear on-chain cache on reset
    core._onchain_bias_cache = None
    core._onchain_last_fetch = 0.0

    await ctx.send("🗑️ History cleared. Running fresh backtest…")

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Exchange not initialized")
        if scanner_was_running:
            core.market_scanner.start()
        return

    total = 0
    for ticker in list(TICKERS):
        for tf in TIMEFRAMES:
            try:
                count = await asyncio.to_thread(backtest_history, exchange, ticker, tf, 3000)
                total += count
                await ctx.send(f"✅ `{ticker}` `{tf}`: {count} signals found")
                await asyncio.sleep(0.5)
            except Exception as e:
                logger.error(f"Reset backtest error: {e}")
                await ctx.send(f"❌ `{ticker}` `{tf}` backtest failed: {e}")

    # Restart the scanner after the backtest
    if scanner_was_running and not core.market_scanner.is_running():
        core.market_scanner.start()

    await ctx.send(f"🎓 Fresh backtest complete! Total signals: **{total}**\nRun `!signals` to see statistics.")

@core.bot.command(name="forcerun")
async def forcerun_cmd(ctx, side: str = "long", ticker: str = "BTC/USDT", tf: str = "1h"):
    side = side.lower()
    if side not in ("long", "short"):
        await ctx.send("Side must be `long` or `short`")
        return

    ticker = ticker.upper()
    tf = tf.lower()

    if tf not in TIMEFRAMES:
        await ctx.send(f"❌ Unknown timeframe. Available: {', '.join(TIMEFRAMES)}")
        return

    if ticker not in TICKERS:
        # an untracked pair is never scanned, so a position opened here would never be closed
        await ctx.send(f"⚠️ `{ticker}` is not a tracked pair. See `!pairs`.")
        return

    await ctx.send(f"Force-running {side.upper()} signal for `{ticker}` `{tf}` (bypassing filters)…")

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Exchange not initialized")
        return

    async with _cmd_lock(ticker, tf):
        try:
            bars = await asyncio.to_thread(exchange.fetch_ohlcv, ticker, tf, limit=100)
            df = parse_ohlcv(bars)

            # BUGFIX BUG-ME001: missing check — IndexError on an empty exchange response
            if not validate_dataframe(df, 50):
                await ctx.send("❌ Not enough data from exchange")
                return

            last_close = float(df["close"].iloc[-2])

            atr14 = calculate_atr(df, ATR_PERIOD)
            fs, fu, fl, fdir = calculate_frama(df, _cfg.FRAMA_LEN, _cfg.FRAMA_MULT)
            idx = len(df) - 2

            sl, sl_desc = calculate_adaptive_sl(last_close, side, ticker, tf, fs, fu, fl, atr14, idx)
            tp1, tp2, tp_desc = calculate_combined_tp(ticker, tf, side, last_close, sl, df, idx, atr14)
            tp = tp2
            risk = abs(last_close - sl)

            # BUGFIX BUG-HI003: this used to do core.state[ticker][tf] = make_state()
            # via st, which irrecoverably destroyed active positions and the whole
            # trade history. Now only the needed fields of the existing state are updated.
            if ticker not in core.state or tf not in core.state.get(ticker, {}):
                core.state.setdefault(ticker, {})[tf] = make_state()

            st = core.state[ticker][tf]
            track_key = "a_active_trade"  # forcerun always operates on the A-track

            # 🆕 FIX: forcerun used to unconditionally overwrite a_active_trade —
            # if the A-track already held a real position, it was lost without a
            # trace (no close, no history record), and its "open" record in
            # signals_history hung forever. Now we simply refuse instead.
            existing = st.get(track_key)
            if existing:
                await ctx.send(
                    f"⚠️ The A-track already has an open position `{existing['side'].upper()}` "
                    f"on `{ticker}` `{tf}` (entry ${format_price(existing['entry'])}). "
                    f"Wait for it to close, or close it manually first."
                )
                return

            st[track_key] = {
                "side": side, "entry": last_close, "sl": sl, "tp": tp, "lev": 3,
                "bar_opened": idx, "bar_opened_time": int(df["timestamp"].iloc[idx]),
            }
            st["a_bars_in_trade"] = 0
            st["a_in_long"] = (side == "long")
            st["a_in_short"] = (side == "short")
            # Update the legacy field for backward compatibility
            st["active_trade"] = st[track_key]
            st["bars_in_trade"] = 0

            # 🆕 FIX: explicitly tag track="a", since forcerun specifically opens a_active_trade
            add_signal_record(ticker, tf, side, last_close, datetime.now(timezone.utc).isoformat(), track="a")
            stats = get_signal_stats(ticker, tf, side)

            rr = round(abs(tp - last_close) / max(risk, 1e-8), 2)
            tp_pct = abs(tp - last_close) / last_close * 100

            embed = discord.Embed(
                title=f"⚡ FORCE SIGNAL {'📈 LONG' if side == 'long' else '📉 SHORT'}",
                color=discord.Color.green() if side == "long" else discord.Color.red(),
            )
            embed.add_field(name="Pair", value=f"**{ticker}**", inline=True)
            embed.add_field(name="TF", value=tf.upper(), inline=True)
            embed.add_field(name="Entry", value=f"${format_price(last_close)}", inline=True)
            embed.add_field(name="SL", value=f"${format_price(sl)}", inline=True)
            embed.add_field(name="TP", value=f"${format_price(tp)} (+{tp_pct:.2f}%)", inline=True)
            embed.add_field(name="R:R", value=f"1:{rr}", inline=True)
            embed.add_field(name="⚠️ WARNING", value="Bypassed all filters — for testing only!", inline=False)
            await ctx.send(embed=embed)

        except Exception as e:
            # Full traceback goes to the log only — sending it to Discord leaks
            # absolute container paths (/app/...) and internal function names.
            logger.error(f"Forcerun error: {e}", exc_info=True)
            await ctx.send("❌ Force run failed. Check logs for details.")


@core.bot.command(name="onchain")
async def onchain_cmd(ctx):
    """Shows the current on-chain analysis (F&G, ETH flows, impact on signals)."""
    if not ONCHAIN_ENABLED:
        await ctx.send(
            "⚠️ On-Chain analysis is disabled.\n"
            "Add these to your environment variables:\n"
            "```\nETHERSCAN_API_KEY=your_key\nCOINGECKO_API_KEY=your_key\n```"
        )
        return

    msg = await ctx.send("⏳ Fetching on-chain data...")
    try:
        bias = await get_onchain_bias()

        # BUGFIX BUG-HI004: do NOT call clear_onchain_cache() on first_run —
        # that reset _prev_balances, and the next call would just report
        # first_run again (infinite loop). On the first run, the baseline is
        # already saved in _prev_balances, and the next hourly cycle in
        # core.market_scanner will compute the real delta on its own. Just
        # report that here.
        if bias.get("flow_data", {}).get("note") == "first_run":
            report = format_onchain_report(bias)
            await msg.edit(content=report + "\n\n⏳ _ETH flow delta will be available in ~1 hour (first run)._")
            return

        if bias.get("flow_data", {}).get("note") == "fetch_failed":
            # don't replace the scanner's cached bias with an "unknown" reading
            await msg.edit(content=format_onchain_report(bias))
            return

        core._onchain_bias_cache = bias
        core._onchain_last_fetch = time.time()
        report = format_onchain_report(bias)
        await msg.edit(content=report)
    except Exception as e:
        await msg.edit(content=f"❌ On-chain error: `{e}`")


def _age_label(ts: int) -> str:
    """'5m ago' / '3h ago' / '2d ago' for a unix timestamp."""
    s = max(0, int(time.time()) - int(ts))
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"


@core.bot.command(name="ethtrace")
async def ethtrace_cmd(ctx, exchange: str = "Binance", min_eth: float = 1000.0):
    """Finds an exchange's NEW wallets: big counterparties of its tracked wallets
    that the bot doesn't track yet (read-only, uses the Etherscan key)."""
    if not _cfg.ETHERSCAN_API_KEY:
        await ctx.send("⚠️ `ETHERSCAN_API_KEY` is not set — `!ethtrace` needs it.")
        return
    if not (min_eth == min_eth and min_eth >= 0):
        await ctx.send("⚠️ `min_eth` must be a non-negative number.")
        return

    msg = await ctx.send(f"⏳ Tracing {exchange} wallets via Etherscan (≈15–30 s)...")
    try:
        res = await trace_exchange_wallets(exchange, min_eth)
    except Exception as e:
        await msg.edit(content=f"❌ Trace error: `{e}`")
        return
    if res.get("error"):
        await msg.edit(content=f"⚠️ {res['error']}")
        return

    head = (
        f"**🔎 {res['exchange']} — untracked counterparties ≥ {res['min_eth']:,.0f} ETH**\n"
        f"Last 100 txs of {res['wallets_checked']} tracked wallets"
        + (f" ({len(res['failed'])} failed: {', '.join(res['failed'])})" if res["failed"] else "")
        + ".\n`out` = sent by the tracked wallet to it, `in` = sent by it to the tracked wallet."
    )
    rows = res["counterparties"]
    if not rows:
        await msg.edit(content=head + "\n\nNothing found. Try a lower threshold, e.g. `!ethtrace "
                       f"{res['exchange']} 200`.")
        return

    blocks = []
    for r in rows:
        blocks.append(
            f"`{r['address']}`\n"
            f"  out **{r['out_eth']:,.0f}** / in **{r['in_eth']:,.0f}** ETH · {r['txs']} tx · "
            f"last {_age_label(r['last_ts'])} · via {', '.join(r['via'])}"
        )
    foot = "\n_Add promising addresses with the web UI (Insights → Verify wallets → Add) or in `EXCHANGE_ETH_ADDRESSES` in `onchain.py`._"
    if res["total_matches"] > len(rows):
        foot = f"\n_Showing top {len(rows)} of {res['total_matches']}._" + foot

    # Discord's limit is 2000 chars per message — split, keeping each block whole
    chunks, cur = [], head
    for b in blocks:
        if len(cur) + len(b) + 2 > 1900:
            chunks.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + b
    chunks.append(cur + foot if len(cur) + len(foot) <= 1900 else cur)
    if len(cur) + len(foot) > 1900:
        chunks.append(foot)

    await msg.edit(content=chunks[0])
    for c in chunks[1:]:
        await ctx.send(c)


@core.bot.command(name="ethverify")
async def ethverify_cmd(ctx, exchange: str = "Binance", min_eth: float = 1000.0):
    """Health check of an exchange's tracked wallets: balance + last activity
    per wallet (keep / remove?) and the untracked big counterparties classified
    add / review / skip. Read-only, ~2 Etherscan calls per wallet."""
    if not _cfg.ETHERSCAN_API_KEY:
        await ctx.send("⚠️ `ETHERSCAN_API_KEY` is not set — `!ethverify` needs it.")
        return
    if not (min_eth == min_eth and min_eth >= 0):
        await ctx.send("⚠️ `min_eth` must be a non-negative number.")
        return

    msg = await ctx.send(f"⏳ Verifying {exchange} wallets via Etherscan (≈25–45 s)...")
    try:
        res = await verify_exchange_wallets(exchange, min_eth)
    except Exception as e:
        await msg.edit(content=f"❌ Verify error: `{e}`")
        return
    if res.get("error"):
        await msg.edit(content=f"⚠️ {res['error']}")
        return

    s = res["summary"]
    head = (
        f"**✅ {res['exchange']} — wallet check** ({len(res['wallets'])} tracked)\n"
        + " · ".join(f"{k} {s[k]}" for k in ("active", "conduit", "holding", "quiet", "stale", "unknown") if s.get(k))
        + (f"\n⚠️ failed: {', '.join(res['failed'])}" if res["failed"] else "")
        + "\n_Heuristics from on-chain activity — confirm on Etherscan before editing the list._"
    )
    blocks = []
    attention = [w for w in res["wallets"] if w["status"] in ("stale", "unknown")]
    if attention:
        blocks.append("**Remove? / re-run**")
        for w in attention:
            bal = "balance n/a" if w["balance_eth"] is None else f"{w['balance_eth']:,.1f} ETH"
            seen = _age_label(w["last_ts"]) if w["last_ts"] else "never"
            blocks.append(
                f"`{w['address']}` ({w['label']})\n  {w['status']}: {w['reason']} · {bal} · last tx {seen}"
            )
    for verdict, title in (("add", "**Add**"), ("review", "**Review** (not added automatically)")):
        group = [c for c in res["candidates"] if c["verdict"] == verdict]
        if not group:
            continue
        blocks.append(title)
        for c in group:
            blocks.append(
                f"`{c['address']}`\n"
                f"  out **{c['out_eth']:,.0f}** / in **{c['in_eth']:,.0f}** ETH · {c['txs']} tx · "
                f"last {_age_label(c['last_ts'])} · via {', '.join(c['via'])}\n  {c['reason']}"
            )
    skipped = sum(1 for c in res["candidates"] if c["verdict"] == "skip")
    foot = f"\n_Skipped {skipped} (stale or not an exchange wallet)._" if skipped else ""
    if res["snippet"]:
        foot += "\n```python\n" + res["snippet"] + "\n```"
    if not blocks:
        await msg.edit(content=head + "\n\nNothing to change." + foot)
        return

    # Discord's limit is 2000 chars per message — split, keeping each block whole
    chunks, cur = [], head
    for b in blocks:
        if len(cur) + len(b) + 2 > 1900:
            chunks.append(cur)
            cur = ""
        cur += ("\n\n" if cur else "") + b
    chunks.append(cur)
    if len(chunks[-1]) + len(foot) <= 1900:
        chunks[-1] += foot
    else:
        chunks.append(foot)

    await msg.edit(content=chunks[0])
    for c in chunks[1:]:
        await ctx.send(c)


@core.bot.command(name="reset_cache")
async def reset_cache_cmd(ctx):
    """Manually resets the HTF bias, on-chain, and derivatives caches.

    Deliberately does NOT touch the spread history — that's a slowly-built
    per-pair statistical baseline (up to SPREAD_HISTORY_MAX_SAMPLES readings
    accumulated over potentially days), not a short-TTL cache; wiping it on
    every routine !reset_cache would throw away warm-up progress for no
    reason. Use !spread reset if you specifically want to restart it.
    """
    clear_htf_cache()
    clear_onchain_cache_full()  # full reset, including the balance baseline
    derivatives.clear_derivatives_cache_full()  # full reset, including the OI baseline
    core._onchain_bias_cache = None
    core._onchain_last_fetch = 0.0
    await ctx.send("✅ HTF bias, On-Chain, and Derivatives caches reset. The next scan will refresh the data.")


@core.bot.command(name="derivatives")
async def derivatives_cmd(ctx, ticker: str = "BTC/USDT"):
    """Shows the current derivatives bias (funding rate, open interest) for a pair."""
    if not _cfg.DERIVATIVES_ENABLED:
        await ctx.send("⚠️ Derivatives analysis is disabled. Enable it from the web dashboard's Settings panel.")
        return
    if _cfg.MARKET_MODE != "futures":
        await ctx.send("⚠️ Derivatives data (funding rate, open interest) only applies in Futures mode. Currently in Spot mode — see `!mode`.")
        return

    ticker = ticker.upper()
    if ticker not in TICKERS:
        await ctx.send(f"⚠️ `{ticker}` is not a tracked pair. See `!pairs`.")
        return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Exchange not initialized")
        return

    msg = await ctx.send(f"⏳ Fetching derivatives data for `{ticker}`...")
    try:
        bias = await derivatives.get_derivatives_bias(exchange, ticker)
        report = derivatives.format_derivatives_report(bias)
        await msg.edit(content=report)
    except Exception as e:
        await msg.edit(content=f"❌ Derivatives error: `{e}`")


@core.bot.command(name="spread")
async def spread_cmd(ctx, ticker: str = "BTC/USDT", action: str = "", confirm: str = ""):
    """Shows the current order book spread for a pair, plus a live preview of
    whether the spread filter would block a signal right now — even while
    ENABLE_SPREAD_FILTER is off (warm-up mode), so you can see how it's
    tracking before switching it on.

    !spread SOL/USDT              — preview
    !spread SOL/USDT reset        — preview a per-pair history reset
    !spread SOL/USDT reset yes    — confirm the reset (warm-up starts over for this pair)
    """
    ticker = ticker.upper()
    if ticker not in TICKERS:
        await ctx.send(f"⚠️ `{ticker}` is not a tracked pair. See `!pairs`.")
        return

    if action.lower() == "reset":
        if confirm.lower() != "yes":
            sample_count = spread.get_sample_count(ticker)
            await ctx.send(
                f"⚠️ This clears {sample_count} accumulated spread sample(s) for `{ticker}` — warm-up starts over.\n"
                f"To confirm, type: `!spread {ticker} reset yes`"
            )
            return
        spread.clear_ticker_cache(ticker)
        await ctx.send(f"✅ Spread history reset for `{ticker}`.")
        return

    exchange = core._exchange_ref
    if exchange is None:
        await ctx.send("❌ Exchange not initialized")
        return

    msg = await ctx.send(f"⏳ Fetching order book for `{ticker}`...")
    try:
        snapshot = await spread.get_spread_snapshot(exchange, ticker)
        if snapshot is None:
            await msg.edit(content=f"❌ Could not fetch order book for `{ticker}`.")
            return

        filter_state = "🟢 ON" if _cfg.ENABLE_SPREAD_FILTER else "⚪ OFF (warm-up/logging only)"
        median = snapshot["rolling_median"]
        median_str = f"{median*100:.3f}%" if median is not None else "n/a (warming up)"
        warmed_up = snapshot["sample_count"] >= _cfg.SPREAD_MIN_SAMPLES_FOR_ANOMALY

        report = (
            f"📏 **Spread — {ticker}**\n"
            f"Filter: {filter_state}\n"
            f"Bid: `{snapshot['bid']}` | Ask: `{snapshot['ask']}`\n"
            f"Spread: `{snapshot['spread_pct']*100:.3f}%`\n"
            f"Rolling median: `{median_str}` ({snapshot['sample_count']}/{_cfg.SPREAD_MIN_SAMPLES_FOR_ANOMALY} samples"
            f"{', warmed up' if warmed_up else ', still warming up'})\n"
            f"_Blocking preview depends on each signal's own SL distance, computed at signal time — "
            f"not shown here since no signal is being evaluated right now._"
        )
        await msg.edit(content=report)
    except Exception as e:
        await msg.edit(content=f"❌ Spread error: `{e}`")


# =====================================================================
# 🤖  AI VERDICT (Gemini second opinion — informational, see ai_filter.py)
# =====================================================================
def _ai_status_text() -> str:
    s = _cfg.ai_filter_settings()
    key = "set" if s["has_key"] else "**missing** (add GEMINI_API_KEY to .env and restart)"
    return (
        f"🤖 **AI verdict** — {'ON' if s['enabled'] else 'OFF'} (informational only, gates nothing)\n"
        f"API key: {key}\n"
        f"Model: `{s['model']}` · timeout: {s['timeout_s']}s\n"
        f"News: RSS headlines (free, no key) {'on' if s['news'] else 'off'} · "
        f"Google Search grounding {'on' if s['grounding'] else 'off'}\n"
        f"Check: `!ai test` · `!ai news test` · change: `!ai on|off` · `!ai news on|off` · `!ai grounding on|off` · "
        f"`!ai model <code>` · `!ai timeout <seconds>` · results: `!aistats`"
    )


@core.bot.command(name="ai")
async def ai_cmd(ctx, action: str = "", value: str = ""):
    """!ai — status; !ai test; !ai on|off; !ai news on|off|test; !ai grounding on|off; !ai model <code>; !ai timeout <seconds>.
    Settings of the Gemini second opinion shown next to each signal (see ai_filter.py, news_feed.py)."""
    a, v = action.lower(), value.lower()
    try:
        if a in ("on", "off"):
            _cfg.update_ai_filter(enabled=(a == "on"))
        elif a == "news" and v in ("on", "off"):
            _cfg.update_ai_filter(news=(v == "on"))
        elif a == "news" and v == "test":
            async with ctx.typing():
                r = await news_feed.test_feeds()
            lines = [f"{'✅' if r['ok'] else '❌'} **News feeds** — {sum(1 for x in r['sources'] if x['ok'])}/{len(r['sources'])} answering"]
            for x in r["sources"]:
                detail = f"{x['count']} items · {x['latency_s']}s" if x["ok"] else x["status"]
                lines.append(f"{'🟢' if x['ok'] else '🔴'} {x['name']} — {detail}")
            if not r["ok"]:
                lines.append("⚠️ No feed answered: verdicts are still requested, but without news (news risk → unknown).")
            await ctx.send("\n".join(lines))
            return
        elif a == "grounding" and v in ("on", "off"):
            _cfg.update_ai_filter(grounding=(v == "on"))
        elif a == "model" and value:
            if not re.fullmatch(r"[A-Za-z0-9._-]{3,80}", value):
                await ctx.send("⚠️ That doesn't look like a model code (letters, digits, `.`, `_`, `-`).")
                return
            _cfg.update_ai_filter(model=value)
        elif a == "timeout" and value.isdigit():
            _cfg.update_ai_filter(timeout_s=int(value))
        elif a == "test":
            async with ctx.typing():
                r = await ai_filter.test_connection()
            lines = [
                f"{'✅' if r['ok'] else '❌'} **AI test** — `{r['model']}` · grounding {'on' if r['grounded'] else 'off'} · {r['latency_s']}s",
                r["message"],
            ]
            lines += [f"⚠️ {w}" for w in r.get("warnings", [])]
            await ctx.send("\n".join(lines))
            return
        elif a:
            await ctx.send("Usage: `!ai` · `!ai test` · `!ai on|off` · `!ai news on|off|test` · `!ai grounding on|off` · `!ai model <code>` · `!ai timeout <seconds>`")
            return
        await ctx.send(_ai_status_text())
    except Exception as e:
        await ctx.send(f"❌ Error: {e}")


@core.bot.command(name="aistats", aliases=["aiverdicts"])
async def aistats_cmd(ctx, origin: str = "live"):
    """!aistats [live|backtest|all] — win rate / PnL of closed trades by AI verdict and by news_risk.
    Only live trades can carry a verdict; compare approve vs reject vs no verdict once n is large enough."""
    try:
        st = ai_filter.compute_stats(origin=origin)
    except ValueError as e:
        await ctx.send(f"⚠️ {e}")
        return
    except Exception as e:
        await ctx.send(f"❌ Error: {e}")
        return

    def row(label: str, g: dict) -> str:
        if not g["n"]:
            return f"{label:<14} n=0"
        return f"{label:<14} n={g['n']:<4} win {g['win_rate'] * 100:5.1f}%   avg {g['avg_pnl_pct']:+.2f}%   sum {g['sum_pnl_pct']:+.1f}%"

    lines = [f"🤖 **AI verdict vs real results** (origin: {st['origin']}, closed trades)", "```"]
    lines += [row(k, st["by_verdict"][k]) for k in ("approve", "neutral", "reject", "none")]
    lines += ["", "by news risk"]
    lines += [row(k, st["by_news_risk"][k]) for k in ("low", "medium", "high")]
    lines.append("```")
    lines.append("`none` = closed trades without a verdict (opened before this feature, or the AI had no answer) — the baseline.")
    if st["open_with_verdict"]:
        lines.append(f"{st['open_with_verdict']} open trade(s) already carry a verdict (counted once they close).")
    lines.append("_Small n proves nothing — wait for a few dozen trades per group before reading anything into the gaps._")
    await _send_chunked(ctx, "\n".join(lines))


# =====================================================================
# 🛠  SHARED HELPERS
# =====================================================================


async def _send_chunked(ctx, msg: str):
    while msg:
        chunk = msg[:1900]
        if len(msg) > 1900:
            chunk = chunk[:chunk.rfind("\n")] if "\n" in chunk else chunk
        await ctx.send(chunk)
        msg = msg[len(chunk):].lstrip("\n")
