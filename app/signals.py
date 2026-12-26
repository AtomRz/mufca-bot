import asyncio
import time
import numpy as np
import pandas as pd
from typing import Tuple, List, Dict, Optional, Any, Callable
from datetime import datetime, timezone
import logging

import ccxt

import config as _cfg
from config import (
    TICKERS,
    TIMEFRAMES,
    ATR_PERIOD,
    ATR_MIN,
    ATR_MAX,
    CHOP_LENGTH,
    CHOP_THRESHOLD,
    COOLDOWN_BARS,
    MAX_ALLOWED_LEV,
    HTF_CACHE_TTL_SECONDS,
    MARKET_MODE,
)
# TARGET_RISK_DEP and MAX_HOLD_BARS are likewise NOT bare-imported: they are
# editable live from the web Settings tab (_cfg.X = ... in web_api.py), so they
# are always read as _cfg.TARGET_RISK_DEP / _cfg.MAX_HOLD_BARS.
# SIGNAL_HISTORY_LIMIT deliberately NOT bare-imported: it's runtime-mutable via
# !tpconfig limit / web_api.py (_cfg.SIGNAL_HISTORY_LIMIT = ...). A bare import
# would bind a stale int copy here that never sees those updates. Same reasoning
# as the indicator params below — always read via _cfg.SIGNAL_HISTORY_LIMIT.
# 🆕 Indicator parameters (FRAMA/MFI/Andean/UT Bot) are now editable live from
# the web UI (Settings), so we access them as _cfg.FRAMA_LEN etc. at the call
# site instead of a bare import — otherwise this name's copy would go stale
# after `_cfg.FRAMA_LEN = ...` in web_api.py.
from indicators import (
    calculate_atr,
    calculate_chop,
    calculate_frama,
    calculate_mfi,
    calculate_andean,
    calculate_ut_bot,
    calculate_supertrend,
    run_kmeans_mfi,
    run_kmeans_mfi_rolling,
    heikin_ashi,
    calculate_hurst,
)
from volume_indicators import (
    volume_flow_signal_v3,
    volume_leverage_adjustment_v3,
)
from state import (
    load_signals_history,
    save_signals_history,
    add_signal_record,
    update_signal_record,
    update_signal_mae_mfe,
    update_raw_outcome,
    raw_extremes_over_bars,
    get_signal_stats,
    calculate_combined_tp,
    apply_tp_obstacle_cap,
    analyze_confidence_components,
    normalize_timestamp,
    is_before_ts,
)
import candles
from utils import safe_fetch_ohlcv, parse_ohlcv, validate_dataframe, Timer, round_price, format_price
from config import ONCHAIN_ENABLED
import spread
import shock_guard
import shadow
import volume_gate
import filter_stats
import autopsy
import missedsim
from sim_pool import SimPool
# 🆕 Market structure (POC/VA/S-R) and relative-strength context — see
# market_structure.py / relative_strength.py docstrings for why these are
# separate modules that know nothing about confidence/TP themselves.
from market_structure import get_market_structure
from relative_strength import get_relative_strength, calc_relative_strength, default_benchmark_for

logger = logging.getLogger(__name__)

# =====================================================================
# 🔄  CROSSOVER HELPERS (module level for reuse)
# =====================================================================

def _lvl_at(lvl, k):
    """Reads a threshold value at index k — works whether `lvl` is a plain
    scalar (the live path's single current-bar level) or a pandas Series
    (the backtest path's point-in-time-correct rolling level, one value per
    bar — see run_kmeans_mfi_rolling)."""
    return float(lvl.iloc[k]) if hasattr(lvl, "iloc") else lvl


def crossover(s, lvl, i):
    if i < 1:
        return False
    return float(s.iloc[i]) > _lvl_at(lvl, i) and float(s.iloc[i-1]) <= _lvl_at(lvl, i-1)

def crossunder(s, lvl, i):
    if i < 1:
        return False
    return float(s.iloc[i]) < _lvl_at(lvl, i) and float(s.iloc[i-1]) >= _lvl_at(lvl, i-1)


def _hurst_passes(hurst_v: float, mode: str, min_deviation: float) -> bool:
    """Shared Hurst regime-clarity check — used by both the live scanner
    (check_signals) and the backtester (backtest_history), which previously
    each had their own copy of this exact 4-line if/elif/else inline
    (flagged in a 2026-09 audit as a duplication risk: two copies drifting
    out of sync on the next edit). NaN (not enough warmed-up bars yet, or a
    zero-variance window) always fails closed rather than passing by
    default.

    mode == "trending_only" (the default) only passes H clearly above 0.5 —
    appropriate for the A/U tracks' trend-following entries. mode ==
    "symmetric" passes H clearly on EITHER side of 0.5 — see
    config.HURST_MODE's docstring for why trending_only measured better
    live for these entry styles."""
    if np.isnan(hurst_v):
        return False
    if mode == "trending_only":
        return (hurst_v - 0.5) >= min_deviation
    return abs(hurst_v - 0.5) >= min_deviation

# ---------------------------------------------------------------------
# Entry-filter bookkeeping shared by the live scanner (counters), the
# backtest (decision + ablation) and the funnel report. One definition of
# "which filter failed" so the three can't drift apart.
# ---------------------------------------------------------------------
FILTER_KEYS = ("frama", "slope", "chop", "atr", "htf", "fake_break", "liq_sweep", "hurst")


def current_filter_flags(ticker: Optional[str] = None, timeframe: Optional[str] = None) -> Dict[str, bool]:
    """On/off state of every backtestable entry filter. With a (ticker, tf) it is
    the set pinned for that pair/timeframe by the auto-tuner (config.filter_flags_for),
    falling back to the global toggles; without, the global toggles."""
    return _cfg.filter_flags_for(ticker, timeframe)


def filter_checks(is_long: bool, frama_dir: int, frama_slope: float, chop_ok: bool, atr_ok: bool,
                  htf_bias: float, fake_break: bool, opposite_liq_sweep: bool, hurst_ok: bool) -> Dict[str, bool]:
    """Pass/fail of every entry filter for one side, ignoring which ones are
    enabled (see failing_filters). `fake_break` is the same-side fake-break flag,
    `opposite_liq_sweep` the opposite-side liquidity-sweep flag (a long is
    rejected by a bearish sweep candle, a short by a bullish one). NaN slope
    fails both sides, same as the original `frama_slope > 0` / `< 0`."""
    if is_long:
        dir_ok, slope_ok, htf_ok = frama_dir == 1, frama_slope > 0, htf_bias == 1
    else:
        dir_ok, slope_ok, htf_ok = frama_dir == -1, frama_slope < 0, htf_bias == -1
    return {
        "frama": bool(dir_ok),
        "slope": bool(slope_ok),
        "chop": bool(chop_ok),
        "atr": bool(atr_ok),
        "htf": bool(htf_ok),
        "fake_break": not fake_break,
        "liq_sweep": not opposite_liq_sweep,
        "hurst": bool(hurst_ok),
    }


def failing_filters(checks: Dict[str, bool], enabled: Dict[str, bool]) -> List[str]:
    """Names of the ENABLED filters that reject this side (empty = passes)."""
    return [k for k in FILTER_KEYS if enabled.get(k, False) and not checks[k]]


def _rs_vp_components(is_long: bool, rel_strength: Optional[Dict], market_structure: Optional[Any]) -> Dict[str, float]:
    """The relative_strength/volume_profile confidence-score components —
    shared between live's calc_confidence() (inside check_signals) and
    backtest_history()'s point-in-time equivalent, same reasoning as
    _hurst_passes() above: one implementation instead of two that could
    silently score the same inputs differently after the next edit to
    either one.

    rel_strength — a relative_strength.calc_relative_strength()-shaped
    dict (or get_relative_strength()'s live wrapper), or None if
    unavailable (e.g. this IS the benchmark itself, or too little aligned
    history exists yet — see default_benchmark_for()).

    market_structure — a market_structure.MarketStructure snapshot, or
    None if unavailable.

    Deliberately kept small (±5) and separate from the core signal
    confirmations: until real outcomes show whether these carry
    information, they should be able to nudge a borderline signal, not
    dominate one the way an equal-weight "+1 per extra confirmation"
    would risk doing with several correlated confirmations already in
    play.
    """
    rs_component = 0
    if rel_strength is not None:
        trend = rel_strength.get("trend")
        if trend == "up":
            rs_component = 5 if is_long else -5
        elif trend == "down":
            rs_component = -5 if is_long else 5

    vp_component = 0
    if market_structure is not None:
        loc = market_structure.price_location
        if loc == "above_vah":
            vp_component = 5 if is_long else -5
        elif loc == "below_val":
            vp_component = -5 if is_long else 5

    return {"relative_strength": rs_component, "volume_profile": vp_component}

def crossover2(s1, s2, i):
    if i < 1:
        return False
    return float(s1.iloc[i]) > float(s2.iloc[i]) and float(s1.iloc[i-1]) <= float(s2.iloc[i-1])

def crossunder2(s1, s2, i):
    if i < 1:
        return False
    return float(s1.iloc[i]) < float(s2.iloc[i]) and float(s1.iloc[i-1]) >= float(s2.iloc[i-1])

def bars_since_crossover2(s1, s2, cur, lookback):
    for k in range(cur, max(cur - lookback - 1, 1), -1):
        if float(s1.iloc[k]) > float(s2.iloc[k]) and float(s1.iloc[k-1]) <= float(s2.iloc[k-1]):
            return cur - k
    return 999

def bars_since_crossunder2(s1, s2, cur, lookback):
    for k in range(cur, max(cur - lookback - 1, 1), -1):
        if float(s1.iloc[k]) < float(s2.iloc[k]) and float(s1.iloc[k-1]) >= float(s2.iloc[k-1]):
            return cur - k
    return 999

def bars_since_crossover(s, lvl, cur, lookback):
    for k in range(cur, max(cur - lookback - 1, 1), -1):
        if float(s.iloc[k]) > _lvl_at(lvl, k) and float(s.iloc[k-1]) <= _lvl_at(lvl, k-1):
            return cur - k
    return 999

def bars_since_crossunder(s, lvl, cur, lookback):
    for k in range(cur, max(cur - lookback - 1, 1), -1):
        if float(s.iloc[k]) < _lvl_at(lvl, k) and float(s.iloc[k-1]) >= _lvl_at(lvl, k-1):
            return cur - k
    return 999

# =====================================================================
# 🧬  HTF BIAS (WITH CACHING)
# =====================================================================

_htf_cache = Timer(HTF_CACHE_TTL_SECONDS)

def clear_htf_cache():
    """Resets the HTF bias cache — call when !htf changes."""
    _htf_cache.clear()

async def get_htf_bias(exchange: ccxt.Exchange, ticker: str, timeframe: str) -> int:
    """Returns the HTF bias, with caching.

    🆕 FIX (Kimi review #9): the cache key used to be f"{ticker}_{timeframe}",
    where timeframe is the trading TF (1h/4h/...), even though HTF bias only
    depends on ticker and the HTF — the timeframe
    parameter never actually factored into the calculation. With multiple
    trading TFs on the same ticker (the normal TICKERS × TIMEFRAMES
    configuration), this produced N identical cache entries and N redundant
    fetches of the same HTF timeframe instead of one.

    The HTF is per trading timeframe now (_cfg.htf_for(): the global HTF_BIAS unless that
    timeframe has its own, e.g. 1h -> 4h). The cache key still carries the HTF itself, so trading
    timeframes that share an HTF still share one entry.
    """
    htf = _cfg.htf_for(timeframe)
    cache_key = f"{ticker}_{htf}"
    cached = _htf_cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        bars = await safe_fetch_ohlcv(exchange, ticker, htf, limit=150)
        if not bars:
            return 0

        df_htf = parse_ohlcv(bars)
        if not validate_dataframe(df_htf, 50):
            return 0

        fs, fu, fl, fdir = calculate_frama(df_htf, _cfg.FRAMA_LEN, _cfg.FRAMA_MULT)
        htf_close = float(df_htf["close"].iloc[-2])
        htf_frama = float(fs.iloc[-2])
        # BUGFIX: FRAMA can return NaN for the first ~22 bars. htf_close >
        # NaN is False under IEEE 754, so an unguarded comparison silently
        # produces bias=-1 (bear) instead of the correct neutral bias=0.
        # Backtest already guards this (see BUG-ME003); live didn't.
        if np.isnan(htf_frama):
            bias = 0
        else:
            bias = 1 if htf_close > htf_frama else -1

        _htf_cache.set(cache_key, bias)
        logger.debug(f"[HTF] {ticker} -> {htf} | bias={'BULL' if bias==1 else 'BEAR'}")
        return bias
    except Exception as e:
        logger.warning(f"HTF Bias ({ticker} {htf}): {e}")
        return 0

# =====================================================================
# 🎯  SL CALCULATION
# =====================================================================

def calculate_sl(
    entry_price: float,
    side: str,
    fs: pd.Series,
    fu: pd.Series,
    fl: pd.Series,
    atr14: pd.Series,
    idx: int
) -> float:
    """Calculates Stop Loss with validation (SL never crosses the entry price).

    BUGFIX BUG-CR002: FRAMA returns NaN for the first ~22 bars (rolling
    windows not yet filled). max(NaN, x) = NaN in Python (IEEE 754), so SL
    became NaN, the rr < MIN_RR and bar_low <= sl checks both evaluated to
    False, and the position opened with no working stop and never closed on SL.
    Fix: if sl_frama = NaN, use sl_atr alone.
    """
    atr_v = max(float(atr14.iloc[idx]), 1e-8)
    if side == "long":
        sl_frama = float(fl.iloc[idx])
        sl_atr = entry_price - 1.5 * atr_v
        # NaN guard: if FRAMA hasn't warmed up — fall back to the ATR stop
        if np.isnan(sl_frama):
            sl = sl_atr
        else:
            sl = max(sl_frama, sl_atr)
        return min(sl, entry_price * 0.995)
    else:
        sl_frama = float(fu.iloc[idx])
        sl_atr = entry_price + 1.5 * atr_v
        # NaN guard
        if np.isnan(sl_frama):
            sl = sl_atr
        else:
            sl = min(sl_frama, sl_atr)
        return max(sl, entry_price * 1.005)

# =====================================================================
# 🛑  ADAPTIVE SL (based on historical MAE)
# =====================================================================

def calculate_adaptive_sl(
    entry_price: float,
    side: str,
    ticker: str,
    timeframe: str,
    fs: pd.Series,
    fu: pd.Series,
    fl: pd.Series,
    atr14: pd.Series,
    idx: int,
    as_of: Optional[str] = None,
    track: Optional[str] = None,
) -> tuple[float, str]:
    """
    Adaptive SL based on historical MAE of winning trades.

    Logic:
    - Only use trades where price came back (exit_type == "tp" or "cancelled") —
      true MAE: price moved against us but came back without touching the stop.
    - Take the SL_MAE_PERCENTILE percentile of these MAE values + an SL_MAE_BUFFER buffer.
    - If there are fewer winning trades than SL_MIN_HISTORY — fall back to a fixed % or ATR-based SL.

    track — "a" | "u" | None. 🆕 FIX: each track is supposed to be
    calibrated off its OWN MAE history — that's the whole reason records
    are tagged with `track` (see state.add_signal_record's docstring) —
    but this pulled history.get(ticker, {}).get(timeframe, {}).get(side, [])
    unfiltered, pooling every track together. Two tracks opening the same
    ticker/tf/side at the same time got byte-identical SL, regardless of
    how differently each track's own trades actually behaved. None (the
    default) keeps the old pooled behavior; open_position() and
    backtest_history() now pass their own track explicitly.

    as_of — ISO timestamp string; same look-ahead-prevention purpose as
    calculate_adaptive_tp's as_of (see state.get_signal_stats' docstring) —
    this pulls its own records independently rather than through
    get_signal_stats/calculate_adaptive_tp, so it needed the same fix
    applied separately. None (the default) for live callers.

    Returns:
        (sl_price, description)
    """
    atr_sl = calculate_sl(entry_price, side, fs, fu, fl, atr14, idx)

    if not _cfg.SL_ADAPTIVE_ENABLED:
        return atr_sl, "frama/atr"

    try:
        history = load_signals_history()
        records = history.get(ticker, {}).get(timeframe, {}).get(side, [])
        if track is not None:
            records = [r for r in records if r.get("track", "a") == track]

        # Winning trades only (price came back without touching the stop)
        # 🆕 FIX: exclude synthetic records (!sim) — they don't reflect real MAE.
        winning = [
            r for r in records
            if r.get("exit_type") in ("tp", "cancelled")
            and r.get("max_adverse_pct", 0) > 0
            and not r.get("synthetic", False)
        ]
        if as_of is not None:
            winning = [r for r in winning if is_before_ts(r.get("timestamp"), as_of)]

        if len(winning) < _cfg.SL_MIN_HISTORY:
            # 🆕 FIX CRITICAL BUG: this used to take the "opposite" FRAMA line —
            # fu (upper) for LONG and fl (lower) for SHORT — trying to get a
            # "wide" stop. In practice this put the SL on the WRONG side of
            # entry: for a long, fu is almost always ABOVE the entry price,
            # meaning SL ended up above entry and didn't protect the position
            # (it would trigger as an "SL" while price was rising, with a
            # positive PnL — exactly what was showing up in !signals when
            # history was thin, < SL_MIN_HISTORY=10 winning trades).
            # atr_sl is already computed above via calculate_sl() — guaranteed
            # to be on the correct side (fl for long, fu for short), plus NaN
            # protection and a clamp so SL never crosses the entry price.
            # Just reuse it.
            sl = atr_sl
            logger.debug(
                f"[ADAPTIVE_SL] {ticker} {timeframe} {side}: "
                f"only {len(winning)} winning trades < {_cfg.SL_MIN_HISTORY} min, "
                f"fallback ATR/FRAMA-SL -> SL={sl:.4f}"
            )
            return sl, f"frama/atr-fallback ({len(winning)}/{_cfg.SL_MIN_HISTORY} wins)"

        mae_values = [r["max_adverse_pct"] / 100 for r in winning]  # convert % → fraction
        mae_percentile = float(np.percentile(mae_values, _cfg.SL_MAE_PERCENTILE * 100))
        mae_with_buffer = mae_percentile + _cfg.SL_MAE_BUFFER

        # 🆕 FIX: TP has an ATR cap (calculate_adaptive_tp), SL didn't have one —
        # an unbounded MAE percentile could give an unreasonably wide stop on
        # outliers in the history. Cap it at SL_MAX_ATR_MULT × ATR.
        atr_v = max(float(atr14.iloc[idx]), 1e-8)
        max_risk_pct = (_cfg.SL_MAX_ATR_MULT * atr_v) / entry_price
        capped = mae_with_buffer > max_risk_pct
        if capped:
            mae_with_buffer = max_risk_pct

        if side == "long":
            sl_adaptive = entry_price * (1 - mae_with_buffer)
            # Never put SL above the entry price
            sl = min(sl_adaptive, entry_price * (1 - _cfg.SL_MIN_DISTANCE_PCT))
        else:
            sl_adaptive = entry_price * (1 + mae_with_buffer)
            # Never put SL below the entry price
            sl = max(sl_adaptive, entry_price * (1 + _cfg.SL_MIN_DISTANCE_PCT))

        desc = (
            f"adaptive MAE p{_cfg.SL_MAE_PERCENTILE*100:.0f} "
            f"{mae_percentile*100:.2f}%+{_cfg.SL_MAE_BUFFER*100:.1f}%"
            f"{' [ATR-capped]' if capped else ''} "
            f"({len(winning)} wins)"
        )
        logger.debug(f"[ADAPTIVE_SL] {ticker} {timeframe} {side}: {desc} → SL={sl:.4f}")
        return sl, desc

    except Exception as e:
        logger.warning(f"[ADAPTIVE_SL] Error, falling back to ATR-SL: {e}")
        return atr_sl, "frama/atr (error)"

# =====================================================================
# 🆕 ON-CHAIN TP/SL SAFETY WRAPPER
# =====================================================================

def apply_onchain_with_safety(
    entry: float,
    sl: float,
    tp: float,
    side: str,
    onchain_bias: Optional[Dict],
    min_rr: float = 1.0,
    max_sl_widen_pct: float = 0.15,  # Maximum SL widening of 15%
) -> Tuple[float, float, str, bool]:
    """
    Applies on-chain multipliers to TP/SL with a safety check.

    Returns: (new_tp, new_sl, desc_suffix, applied_ok)
    applied_ok = False if on-chain degraded R:R below min_rr and was rejected
    """
    if not onchain_bias or not ONCHAIN_ENABLED:
        return tp, sl, "", True

    if side == "long":
        tp_mult = onchain_bias.get("tp_mult_long", 1.0)
        sl_mult = onchain_bias.get("sl_mult_long", 1.0)
    else:
        tp_mult = onchain_bias.get("tp_mult_short", 1.0)
        sl_mult = onchain_bias.get("sl_mult_short", 1.0)

    if abs(tp_mult - 1.0) < 1e-9 and abs(sl_mult - 1.0) < 1e-9:
        return tp, sl, "", True

    risk_before = abs(entry - sl)
    reward_before = abs(tp - entry)
    rr_before = reward_before / max(risk_before, 1e-8)

    # Apply the multipliers
    if side == "long":
        new_tp = entry + reward_before * tp_mult
        # SL mult > 1 = SL farther (wider), < 1 = SL closer
        new_sl = entry - risk_before * sl_mult
    else:
        new_tp = entry - reward_before * tp_mult
        new_sl = entry + risk_before * sl_mult

    desc_suffix = ""

    # 🆕 FIX: SL-widen cap moved BEFORE the RR check (was after, with an early
    # `return` in the RR branch — if on-chain widened SL enough to also drop RR
    # below min_rr, the function returned from the RR branch first and the SL
    # cap below was never reached, silently letting SL through wider than
    # max_sl_widen_pct). Capping first means the RR check afterwards always
    # operates on the already-capped risk, so neither guarantee can undercut
    # the other regardless of which condition triggers.
    risk_after = abs(entry - new_sl)
    sl_widen = (risk_after - risk_before) / risk_before
    if sl_widen > max_sl_widen_pct:
        logger.warning(f"[ONCHAIN-SAFETY] SL widened {sl_widen:.1%} > max {max_sl_widen_pct:.1%}, capping")
        if side == "long":
            new_sl = entry - risk_before * (1 + max_sl_widen_pct)
        else:
            new_sl = entry + risk_before * (1 + max_sl_widen_pct)
        risk_after = abs(entry - new_sl)
        desc_suffix = f" | OC×TP{tp_mult}/SL{sl_mult} [SL capped +{max_sl_widen_pct:.0%}]"

    reward_after = abs(new_tp - entry)
    rr_after = reward_after / max(risk_after, 1e-8)

    # If RR is still below the minimum (due to the on-chain TP multiplier or
    # the SL cap above) — roll TP back to the minimum allowed, preserving the
    # on-chain direction where possible.
    if rr_after < min_rr:
        logger.warning(f"[ONCHAIN-SAFETY] RR degraded {rr_before:.2f} -> {rr_after:.2f} (below {min_rr}), using conservative")
        if side == "long":
            # Minimum TP = entry + risk_after * min_rr, but never worse than the original TP
            safe_tp = entry + risk_after * min_rr
            new_tp = max(safe_tp, tp)
        else:
            safe_tp = entry - risk_after * min_rr
            new_tp = min(safe_tp, tp)

        reward_after = abs(new_tp - entry)
        rr_after = reward_after / max(risk_after, 1e-8)
        desc_suffix += f" | OC×TP{tp_mult}/SL{sl_mult} [SAFETY: RR capped @ {rr_after:.2f}]"
        return new_tp, new_sl, desc_suffix, False

    if not desc_suffix:
        desc_suffix = f" | OC×TP{tp_mult}/SL{sl_mult} [RR {rr_before:.2f}→{rr_after:.2f}]"
    return new_tp, new_sl, desc_suffix, True

# =====================================================================
# 📊  TP/SL CHECK
# =====================================================================

def _tp1_moved_sl(entry: float, tp1_price: float, side: str, fraction: Optional[float] = None) -> float:
    """New SL after a TP1 hit, per config.TP1_SL_FRACTION. Factored out so
    bot.py's live TP1-hit block, check_tp_sl_hit() below, and
    backtest_history() all compute the exact same number — previously only
    bot.py had this formula, so the closed-bar/backtest paths had no way to
    apply a TP1-driven SL move at all (see SAME_BAR_TP1_POLICY).

    fraction — 🆕 (external review, TP1-mode comparison): explicit override
    of config.TP1_SL_FRACTION for this one call. None (the default) reads
    the live config, exactly as before this parameter existed — every
    existing caller is unaffected. Used by backtest_history()'s own
    tp1_sl_fraction parameter, which tp1_mode_comparison.py sets to
    replay history under breakeven/quarter/half/three-quarter without
    touching the live TP1_SL_MODE setting.
    """
    frac = _cfg.TP1_SL_FRACTION if fraction is None else fraction
    return entry + frac * (tp1_price - entry) if side == "long" else entry - frac * (entry - tp1_price)


def check_tp_sl_hit(state: Dict, high: float, low: float, track: str = "a",
                     bar_time: Optional[int] = None,
                     ticker: Optional[str] = None, tf: Optional[str] = None) -> Optional[str]:
    """Checks whether TP or SL was hit for the given track.

    🆕 A single bar's high/low can't tell you which was actually touched
    first intrabar if both SL and TP2 fall within its range — see
    config.SAME_BAR_EXIT_POLICY ("sl_first", the only option implemented):
    SL is checked before TP2 below, consistently with backtest_history()'s
    equivalent block, so live and backtest agree on the same conservative
    resolution of that ambiguity.

    🆕 FIX BUG-LO009 (found by Kimi audit): the SL moved after TP1 used to be
    checked against ANY bar, including ones that closed BEFORE the move
    happened — their low/high were printed before price ever even touched
    TP1, and are almost guaranteed to be below (for long) the new
    halfway/breakeven level. This produced a false "sl" on the very first
    scan after a TP1 hit, at a price the market never actually touched after
    the move. bar_time + trade["sl_moved_after_bar"] (set in bot.py at the
    moment of the move) excludes such bars.

    🆕 FIX (2026-09, real trade + Kimi audit): before this fix, TP1 was
    invisible to this function entirely — the ONLY way trade["tp1_hit"]
    ever became True was bot.py's live ticker poll, once per scan cycle.
    A bar that pierced TP1 and then reversed back through the ORIGINAL SL
    before that poll ever sampled the touch closed as a flat "sl" (full
    loss), with no trace that TP1 had in fact printed on that very bar's own
    low/high. Now, whenever this bar's range crosses BOTH TP1 and the
    original SL and TP1 hasn't already been credited, config.SAME_BAR_TP1_
    POLICY decides the ambiguous ordering the same way SAME_BAR_EXIT_POLICY
    decides SL-vs-TP2: under "tp1_first" (the default), trade["tp1_hit"]
    and trade["sl"] are updated in place (mirroring bot.py's live TP1
    block) BEFORE the sl/tp2 checks run below, so a caller reading
    trade["sl"] right after this call already sees the moved, tighter stop
    — close_trade() then labels the exit "sl_after_tp1" with the correct
    blended PnL automatically, no changes needed at the call site. Under
    "sl_first", this block is a no-op and behavior is unchanged from
    before.

    ticker/tf are optional and used ONLY for the [TP1-CLOSEDBAR] log line
    below — check_tp_sl_hit() itself doesn't need them for anything else.
    Passing None just means that one log line is skipped, everything else
    behaves the same either way."""
    trade = state.get(f"{track}_active_trade")
    if not trade:
        return None

    side = trade["side"]
    tp = trade["tp"]

    sl_valid_from = trade.get("sl_moved_after_bar")
    sl_applicable = sl_valid_from is None or (bar_time is not None and bar_time > sl_valid_from)

    # 🆕 FIX (2026-09): see the docstring above. Only meaningful when the
    # ORIGINAL (pre-TP1) SL is what's in play — once TP1 is already
    # credited, trade["sl"] is already the moved stop and this whole
    # question doesn't apply.
    tp1_price = trade.get("tp1")
    if (
        _cfg.SAME_BAR_TP1_POLICY == "tp1_first"
        and not trade.get("tp1_hit")
        and tp1_price is not None
        and sl_applicable
    ):
        sl_touch = (side == "long" and low <= trade["sl"]) or (side == "short" and high >= trade["sl"])
        tp1_touch = (side == "long" and high >= tp1_price) or (side == "short" and low <= tp1_price)
        tp2_touch = (side == "long" and high >= tp) or (side == "short" and low <= tp)
        # tp2_touch is excluded here: reaching TP2 directly already implies
        # crossing TP1 on the way (tp1 sits strictly between entry and tp2)
        # and is an unambiguous full win either way — nothing to resolve.
        if sl_touch and tp1_touch and not tp2_touch:
            old_sl = trade["sl"]
            new_sl = _tp1_moved_sl(trade["entry"], tp1_price, side)
            trade["tp1_hit"] = True
            trade["sl"] = new_sl
            # Same guard bot.py's _apply_tp1 sets: the moved stop must never
            # be tested against this bar or earlier ones on a later call. The
            # current flow always closes the trade in this same call (the
            # moved SL lies inside this bar's range), so this is a no-op
            # today — it just keeps BUG-LO009's guard from silently
            # depending on that.
            if bar_time is not None:
                trade["sl_moved_after_bar"] = bar_time
            # 🆕 FIX (Kimi audit, dedup pass 2): the live-poll TP1 credit in
            # bot.py always logs (see [TP1]/[TP1-SL]/[LIVE-SL] there) — this
            # closed-bar credit path used to be silent, so comparing the
            # bot's log against the exchange for a trade like this had no
            # trace of WHY the exit got labeled sl_after_tp1. Distinct tag
            # ([TP1-CLOSEDBAR], not [TP1]) so a log grep can tell which path
            # actually caught it — useful signal on its own for how often
            # the live poll is missing quick wicks vs. this fallback.
            logger.info(
                f"[TP1-CLOSEDBAR] {ticker or '?'} {tf or '?'} {track.upper()}-track | "
                f"bar (high={high}, low={low}) crossed both TP1={tp1_price} and original SL={old_sl} | "
                f"SAME_BAR_TP1_POLICY=tp1_first → TP1 credited, SL moved {old_sl} -> {new_sl}"
            )

    sl = trade["sl"]

    tp2_reached = (high >= tp) if side == "long" else (low <= tp)
    if tp2_reached and not (sl_applicable and ((low <= sl) if side == "long" else (high >= sl))):
        # 🆕 FIX (Kimi audit): reaching TP2 necessarily passed through TP1
        # (tp1 sits strictly between entry and tp2). If neither the 1m-candle
        # check nor the live poll credited TP1 beforehand, close_trade() would
        # book the whole position at TP2 instead of the 50/50 TP1+TP2 blend
        # backtest_history() records for the identical price path
        # (tp1_reached is set there on a direct TP2 touch) — live and
        # backtest moved_pct would stop being comparable in
        # signals_history.json, the very sample adaptive TP learns from.
        if not trade.get("tp1_hit") and tp1_price is not None:
            trade["tp1_hit"] = True
            trade["sl"] = _tp1_moved_sl(trade["entry"], tp1_price, side)
            if bar_time is not None:
                trade["sl_moved_after_bar"] = bar_time
            logger.info(
                f"[TP1-CLOSEDBAR] {ticker or '?'} {tf or '?'} {track.upper()}-track | "
                f"bar (high={high}, low={low}) reached TP2={tp} directly → TP1={tp1_price} credited first"
            )
        return "tp"

    if side == "long":
        if sl_applicable and low <= sl:
            return "sl"
    else:
        if sl_applicable and high >= sl:
            return "sl"
    return None

def close_trade(state: Dict, exit_price: float, result: str, ticker: str, tf: str, track: str = "a",
                 close_time_ms: Optional[int] = None) -> Optional[Dict]:
    """Closes the active position for the given track (a or u).

    close_time_ms — 🆕 FIX (live/backtest cooldown parity): the moment the
    cooldown (last_{track}_{side}_time) is armed from — see the comment in
    open_position for why this moved here from entry. Callers that close
    against a specific closed bar (check_signals) pass that bar's timestamp,
    matching backtest's exit_idx-based cooldown exactly. Callers that close
    against a live ticker touch between bar closes (bot.py's TP1/SL poll)
    leave this None and get the current wall-clock time — close enough,
    since those closes are detected within ~1s of the real touch.
    """
    trade_key = f"{track}_active_trade"
    trade = state.get(trade_key)
    if not trade:
        return None

    entry = trade["entry"]
    side = trade["side"]
    bars_key = f"{track}_bars_in_trade"
    bars_held = state.get(bars_key, 0)

    state[f"last_{track}_{side}_time"] = close_time_ms if close_time_ms is not None else int(time.time() * 1000)

    tp1_hit = bool(trade.get("tp1_hit"))
    tp1_price = trade.get("tp1")

    # 🆕 FIX: if TP1 was already hit (50% closed in practice manually on the
    # exchange, SL on the remaining 50% moved to breakeven/half_tp1), the
    # real PnL is the average between the half locked in at TP1 and the
    # result of the second half, not a naive entry→exit_price over the whole
    # position (see the detailed comment in state.update_signal_record).
    if tp1_hit and tp1_price is not None:
        tp1_leg_pct = (tp1_price - entry) / entry * 100 if side == "long" else (entry - tp1_price) / entry * 100
        remainder_leg_pct = (exit_price - entry) / entry * 100 if side == "long" else (entry - exit_price) / entry * 100
        pnl_pct = (tp1_leg_pct + remainder_leg_pct) / 2
    else:
        pnl_pct = (exit_price - entry) / entry * 100 if side == "long" else (entry - exit_price) / entry * 100

    # 🆕 FIX BUG-LO008: a trade where TP1 already gave profit and the
    # remainder closed at the moved SL (breakeven/half_tp1) used to be
    # labeled with result "sl" — the same label as a full loss at the
    # original SL with no partial close at all. pnl_pct was already computed
    # correctly (see above), but the binary result/exit_type label distorted
    # the hit rate (_calculate_hit_rate in state.py) and the TP percentile
    # auto-calibration — a trade with a net positive outcome was counted as
    # a plain loss on par with a genuine full loss. A separate
    # "sl_after_tp1" label lets it count as a partial success instead of a loss.
    result_label = "sl_after_tp1" if (result == "sl" and tp1_hit) else result

    # How long this track+side stays blocked: longer after a full stop-out
    # (config.COOLDOWN_AFTER_SL_BARS), COOLDOWN_BARS otherwise. Read by
    # cooldown_ok() in check_signals next to last_{track}_{side}_time.
    state[f"last_{track}_{side}_cd_bars"] = _cfg.cooldown_bars_after(result_label)

    closed_trade = {
        "side": side,
        "entry": entry,
        "sl": trade["sl"],
        "tp": trade["tp"],
        "exit": exit_price,
        "exit_time": datetime.now(timezone.utc).isoformat(),
        "result": result_label,
        "pnl_pct": round(pnl_pct, 4),
        # 🆕 (external review, P3): this is a signal bot, not an execution
        # bot (see the TP1 comment above) — it never places a real order on
        # the exchange for the 50% partial close. pnl_pct after a TP1 hit is
        # therefore a MODELLED figure that assumes the person actually
        # closed half the position manually at TP1, not a verified fill.
        # Flagged explicitly here so any downstream consumer (Discord
        # embeds, the web History panel, !history) can label it as such
        # instead of presenting it as equivalent to a single-exit PnL.
        "pnl_is_modelled": tp1_hit,
        "bars_held": bars_held,
        "lev": trade.get("lev", 1),
        "track": track,
        "tp1_hit": tp1_hit,
    }

    history_key = f"{track}_trade_history"
    state[history_key].append(closed_trade)
    state[history_key] = state[history_key][-50:]

    # 🆕 REMOVED: the generic (non-tracked) state["trade_history"] used to
    # be appended here too, duplicating every closed trade into a 4th list
    # on top of a_/u_trade_history. Its only reader was the old
    # !history Discord command (see discord_commands.py), which read
    # core.state directly and therefore got silently wiped on every
    # _reset_states_after_regime_change() (mode/htf/indicator changes,
    # web_api.py) even with no trade open at the time. !history was
    # switched to read signals_history.json instead (same source as the
    # web dashboard's History tab, which never had this bug), so this
    # field has no reader left anywhere in the codebase — removed instead
    # of carrying dead weight in every scan and in bot_state_snapshot.json.

    # 🆕 FIX: pass track through so we don't accidentally close the other
    # track's record (A and U can simultaneously hold a position on the same
    # side for the same ticker/tf)
    update_signal_record(ticker, tf, side, exit_price, result_label, bars_held, track=track,
                          tp1_hit=tp1_hit, tp1_price=tp1_price)

    state[trade_key] = None
    state[bars_key] = 0
    notified_key = f"{track}_last_closure_notified"
    state[notified_key] = False

    # 🆕 FIX: generalized from `if track == "a": ... else: (assumed "u")` —
    # the per-track flags are reset by name so a closing trade can never
    # reset another track's in_long/in_short flags.
    state[f"{track}_in_long"] = False
    state[f"{track}_in_short"] = False

    state["active_trade"] = state.get("a_active_trade") or state.get("u_active_trade")
    state["bars_in_trade"] = max(state.get("a_bars_in_trade", 0), state.get("u_bars_in_trade", 0))
    state["last_closure_notified"] = state.get("a_last_closure_notified", False) and state.get("u_last_closure_notified", False)

    logger.info(f"[TRADE] Closed {track.upper()}-track {side.upper()} | PnL: {pnl_pct:.2f}% | Result: {result.upper()}")
    return closed_trade


# =====================================================================
# 🆕 UNIFIED POSITION OPENING (replaces 4 duplicated blocks)
# =====================================================================

def forming_bar_breaches_sl(side: str, sl: float, bar_low: float, bar_high: float) -> bool:
    """True when the still-forming bar has already traded through the stop.

    Pure helper behind ENTRY_FORMING_BAR_GUARD. The signal's entry is the close of
    the last CLOSED bar, but the scan that opens the trade may run well into the next
    bar. If that forming bar's low (long) / high (short) is already at or beyond the
    SL, the position could never have been held: the stop was crossed before the bot
    even published the signal.
    """
    if side == "long":
        return bar_low <= sl
    return bar_high >= sl


async def open_position(
    state: Dict[str, Any],
    track: str,
    side: str,
    close_v: float,
    fs: pd.Series,
    fu: pd.Series,
    fl: pd.Series,
    atr14: pd.Series,
    df: pd.DataFrame,
    idx: int,
    ticker: str,
    timeframe: str,
    regime: str,
    vol_info: Dict,
    oc_lev_delta: int,
    onchain_bias: Optional[Dict],
    dry_run: bool,
    calc_confidence,
    MIN_RR: float,
    spread_info: Optional[Dict] = None,
    market_structure: Optional[Any] = None,
    forming_bar: Optional[Tuple[float, float]] = None,
) -> Optional[Tuple]:
    """
    Unified position opening logic for any track (a/u) and side (long/short).
    Returns signal tuple if position opened, None if filtered out.

    forming_bar — (low, high) of the still-forming bar, passed ONLY by the live path
    (check_signals, not dry_run). When it already trades through the SL the signal is
    skipped (ENTRY_FORMING_BAR_GUARD). None (backtest, shadow) disables the check.
    """
    trade_key = f"{track}_active_trade"
    if state.get(trade_key):
        return None

    sl, sl_desc = calculate_adaptive_sl(close_v, side, ticker, timeframe, fs, fu, fl, atr14, idx, track=track)

    # 🆕 FIX: leverage used to be computed BEFORE calling calculate_adaptive_sl,
    # from a rough estimate of the FRAMA channel width (frama_sl_long/short in
    # check_signals) — i.e. leverage didn't match the real risk that the
    # adaptive SL (historical MAE percentile) actually determined. Now it's
    # computed from the actual sl.
    atr_v = max(float(atr14.iloc[idx]), 1e-8)
    sl_atr_mult = max(1.0, min(3.5, abs(close_v - sl) / atr_v))
    lev = max(1, min(MAX_ALLOWED_LEV, int(_cfg.TARGET_RISK_DEP / max(sl_atr_mult, 0.1))))
    if regime == "CHAOS":
        lev = max(1, int(lev * 0.5))
    if regime == "TREND":
        lev = min(MAX_ALLOWED_LEV, int(lev * 1.2))
    lev, vol_lev_reason = volume_leverage_adjustment_v3(vol_info, side, lev)
    lev = max(1, min(MAX_ALLOWED_LEV, lev + oc_lev_delta))

    tp1, tp2, tp_desc = calculate_combined_tp(ticker, timeframe, side, close_v, sl, df, idx, atr14, regime, track=track)
    tp = tp2  # primary TP for R:R calculations and filters — we use tp2
    tp_desc = f"SL:{sl_desc} | {tp_desc}"

    if side == "long":
        risk = abs(close_v - sl)
        reward = abs(tp - close_v)
    else:
        risk = abs(sl - close_v)
        reward = abs(close_v - tp)
    rr = reward / max(risk, 1e-8)

    tp, sl, oc_desc, oc_ok = apply_onchain_with_safety(
        close_v, sl, tp, side, onchain_bias, min_rr=MIN_RR
    )
    tp_desc += oc_desc

    # 🆕 TP obstacle cap (external review, TP-obstacle stage): applied
    # here — after the on-chain adjustment, before TP1 is proportionally
    # rebuilt from tp2 below — so TP1 always stays consistent with
    # whatever TP2 actually ends up being executed at, capped or not.
    cap_info = apply_tp_obstacle_cap(close_v, side, sl, tp, market_structure, MIN_RR)
    tp = cap_info["tp2"]
    if cap_info["cap_reason"]:
        tp_desc += f" | capped@{cap_info['cap_reason']}"

    # Recompute TP1 proportionally if on-chain changed TP2.
    # Without this, when tp_mult < 1.0, TP1 > TP2 becomes possible (for a
    # short, TP1 < TP2).
    if abs(tp - close_v) > 1e-8 and abs(tp2 - close_v) > 1e-8:
        ratio = abs(tp - close_v) / abs(tp2 - close_v)
        if side == "long":
            tp1 = round_price(close_v + (tp1 - close_v) * ratio)
        else:
            tp1 = round_price(close_v - (close_v - tp1) * ratio)

    # 🆕 GUARD: make sure tp1 stays between entry and tp (no farther than tp,
    # no closer than entry).
    # 🆕 FIX (Kimi review #11): the lower bound used to be exactly close_v —
    # under heavy on-chain TP compression (tp_mult << 1) the proportional
    # recalculation could yield tp1 == close_v, closing 50% of the position
    # at entry with zero PnL. Now the minimum is entry±0.1% (reusing
    # SL_MIN_DISTANCE_PCT, the same "not zero" threshold already used for
    # SL), then we re-clamp against tp so the order of operations can't push
    # tp1 past tp.
    if side == "long":
        tp1 = max(tp1, close_v * (1 + _cfg.SL_MIN_DISTANCE_PCT))
        tp1 = min(tp1, tp)       # tp1 no farther than tp
    else:
        tp1 = min(tp1, close_v * (1 - _cfg.SL_MIN_DISTANCE_PCT))
        tp1 = max(tp1, tp)       # tp1 no farther than tp (for short, tp < entry)

    if side == "long":
        risk = abs(close_v - sl)
        reward = abs(tp - close_v)
        bar_extreme = float(df["low"].iloc[idx])
        extreme_violation = bar_extreme <= sl
    else:
        risk = abs(sl - close_v)
        reward = abs(close_v - tp)
        bar_extreme = float(df["high"].iloc[idx])
        extreme_violation = bar_extreme >= sl

    rr = reward / max(risk, 1e-8)

    track_label = _cfg.TRACK_LABELS[track]
    signal_label = f"{track_label} BUY  ({_cfg.TRACK_NAMES[track]})" if side == "long" else \
                   f"{track_label} SELL ({_cfg.TRACK_NAMES[track]})"

    in_long_key = f"{track}_in_long"
    in_short_key = f"{track}_in_short"
    last_bar_key = f"last_{track}_{side}_bar"
    bars_key = f"{track}_bars_in_trade"

    # 🆕 FIX: this used to reset last_bar_key = None on a filter rejection,
    # which zeroed the cooldown and made the signal retry opening on every
    # scan cycle (every ~20s) until a new bar arrived — wasted work and log
    # spam. Now last_bar_key is left untouched: cooldown (COOLDOWN_BARS)
    # works as intended, in_long/in_short just clears the "in position" flag.
    if rr < MIN_RR:
        logger.info(f"[FILTER] {ticker} {timeframe} {track_label}-{side.upper()} skipped — R:R={rr:.2f} < {MIN_RR}")
        if not dry_run:
            state[in_long_key] = False
            state[in_short_key] = False
        return None

    if extreme_violation:
        logger.info(f"[FILTER] {ticker} {timeframe} {track_label}-{side.upper()} skipped — bar extreme violates SL")
        if not dry_run:
            state[in_long_key] = False
            state[in_short_key] = False
        return None

    # 🆕 Entry guard (live only): the forming bar has already traded through the SL, so
    # the entry at the previous close was never reachable. Skip instead of opening a
    # position that the intrabar replay would immediately book as an SL loss.
    if (_cfg.ENTRY_FORMING_BAR_GUARD and forming_bar is not None
            and forming_bar_breaches_sl(side, sl, forming_bar[0], forming_bar[1])):
        logger.info(
            f"[FILTER] {ticker} {timeframe} {track_label}-{side.upper()} skipped — forming bar already through SL "
            f"(entry={close_v}, sl={sl}, bar low={forming_bar[0]}, high={forming_bar[1]})"
        )
        if not dry_run:
            state[in_long_key] = False
            state[in_short_key] = False
        return None

    # 🆕 Order book spread gate — live-only (see spread.py's module
    # docstring: spread_info is always None during backtest_history(), so
    # this is a structural no-op there, not a bug). Uses this specific
    # signal's own SL distance (risk/close_v), not a flat percent — see the
    # SPREAD section in config.py for why.
    if _cfg.ENABLE_SPREAD_FILTER and spread_info is not None:
        sl_distance_pct = risk / max(close_v, 1e-8)
        gate = spread.evaluate_spread_gate(spread_info, sl_distance_pct)
        if gate["blocked"]:
            logger.info(
                f"[FILTER] {ticker} {timeframe} {track_label}-{side.upper()} skipped — "
                f"spread too wide (reason={gate['reason']}, spread={gate.get('spread_pct', 0)*100:.3f}%, "
                f"eats_sl={gate.get('eats_sl_pct', 0)*100:.0f}%)"
            )
            if not dry_run:
                state[in_long_key] = False
                state[in_short_key] = False
            return None

    state[trade_key] = {
        "side": side,
        "entry": close_v,
        "sl": sl,
        "tp": tp,    # TP2 — target for 100% of the position (execution target: capped if applicable)
        "tp1": tp1,  # TP1 — statistical, target for 50% of the position
        "lev": lev,
        "bar_opened": idx,
        # 🆕 FIX: besides the positional idx (only valid for the df the
        # signal was computed on) we also store the real bar timestamp — so
        # !chart can reliably locate the right bar in its OWN, independently
        # fetched df.
        "bar_opened_time": int(df["timestamp"].iloc[idx]),
        "tp1_hit": False,  # flag: TP1 notification already sent
        # 🆕 (external review, TP-obstacle stage): tp_raw is what
        # calculate_combined_tp() actually produced, before any obstacle
        # cap — kept alongside the executed "tp" purely for the record;
        # nothing reads it back to affect trading decisions today.
        "tp_raw": cap_info["tp2_raw"],
        "cap_reason": cap_info["cap_reason"],
        "cap_level": cap_info["cap_level"],
    }
    state[bars_key] = 0

    # 🆕 FIX BUG-LO006: the cooldown (last_{track}_{side}_time, read by
    # cooldown_ok in check_signals) used to be armed in check_signals BEFORE
    # open_position was even called — meaning even an attempt rejected here
    # (R:R < MIN_RR or extreme_violation just above) already blocked the next
    # COOLDOWN_BARS bars, even though no trade was actually opened.
    # BUGFIX (live/backtest cooldown parity): this used to arm
    # last_{track}_{side}_time HERE, on ENTRY — but backtest_history() has
    # always counted COOLDOWN_BARS from the EXIT bar (next_available_idx =
    # exit_idx + COOLDOWN_BARS), so live let a new entry back in sooner than
    # backtest ever would for the same trade (the cooldown could even lapse
    # while the position was still open, since nothing here waits for it to
    # close). The debug/backward-compat bar-index fields are still recorded
    # at entry; the actual cooldown gate (last_{track}_{side}_time) is now
    # armed in close_trade(), on exit, matching backtest.
    if not dry_run:
        bar_idx_val = idx
        state[f"{track}_{side}_bar"] = bar_idx_val
        state[last_bar_key] = bar_idx_val               # debug/backward compatibility

    # 🆕 conf is now computed before add_signal_record() so the persisted
    # record can carry *why* the score came out the way it did
    # (confidence_components) instead of the score being purely ephemeral
    # display info as before.
    conf, confidence_components = calc_confidence(side == "long")

    if not dry_run:
        # 🆕 FIX: pass track through so A- and U-track records don't get mixed up in history
        add_signal_record(ticker, timeframe, side, close_v, datetime.now(timezone.utc).isoformat(), regime,
                           track=track, confidence_components=confidence_components,
                           tp_raw=cap_info["tp2_raw"], cap_reason=cap_info["cap_reason"], cap_level=cap_info["cap_level"])

    stats = get_signal_stats(ticker, timeframe, side, regime, track=track)

    return (signal_label, close_v, regime, lev, int(df["timestamp"].iloc[idx]), conf, sl, tp, tp1, risk, stats, tp_desc)

# =====================================================================
# 🧠  CHECK SIGNALS (MAIN LOGIC)
# =====================================================================

async def check_signals(
    exchange: ccxt.Exchange,
    ticker: str,
    timeframe: str,
    state: Dict[str, Any],
    dry_run: bool = False,
    onchain_bias: Optional[Dict] = None,
    spread_info: Optional[Dict] = None,
) -> Tuple[List[Tuple], Optional[int], str, int]:
    """
    Checks signals for a pair/timeframe.
    Returns: (signals, bar_time, regime, leverage)
    dry_run=True       — doesn't write signals to history (used by !scan).
    onchain_bias=dict  — data from onchain.get_onchain_bias(), affects TP/SL/lev/confidence.
    spread_info=dict   — one already-fetched order book snapshot from
                         spread.get_spread_snapshot(), evaluated against
                         this signal's own SL distance. Live-only (see
                         spread.py's module docstring) — None during
                         backtest_history(), where this gate is a no-op.
    """
    try:
        htf_bias = await get_htf_bias(exchange, ticker, timeframe)

        bars = await safe_fetch_ohlcv(exchange, ticker, timeframe, limit=900)
        if not bars:
            return [], None, "NO_DATA", 1

        df = parse_ohlcv(bars)
        if not validate_dataframe(df, 100):
            return [], None, "NO_DATA", 1

        current_bar_time = int(df["timestamp"].iloc[-2])
        is_new_bar = (
            state["last_processed_bar_time"] is None or
            current_bar_time > state["last_processed_bar_time"]
        )
        # 🆕 FIX (external review): last_processed_bar_time used to be
        # committed HERE, immediately after being read — before almost the
        # entire rest of this function runs (indicators, market structure,
        # relative strength, confidence, open_position calls, TP capping).
        # The whole function body is wrapped in one try/except below that
        # catches any exception and returns [], None, "ERROR", 1 — but by
        # then last_processed_bar_time was already updated. On the retry,
        # is_new_bar would read False for a bar that was never actually
        # processed, and since sig_u_long/short is
        # gated on `and is_new_bar`, that bar's U signal opportunity
        # would be silently lost forever (A-track has its own separate
        # last_a_*_attempt_bar guard and isn't affected the same way).
        # The commit now happens only at the bottom, right before the
        # single successful return — see the matching line there. Any
        # exception before that point leaves last_processed_bar_time
        # untouched, so a retry correctly sees this bar as still new.

        last_high = float(df["high"].iloc[-2])
        last_low = float(df["low"].iloc[-2])
        last_close = float(df["close"].iloc[-2])

        for track in _cfg.TRACKS:
            # 🆕 (external review, TP-obstacle stage): a just-closed record may
            # still be inside its raw-outcome observation window (see
            # update_raw_outcome()). Checked for both sides since we don't know
            # here which side the most recently closed trade was on.
            # 🆕 FIX: this used to run ONLY in an `else` branch below — i.e. only
            # while the track had no active trade and no pending order. A new
            # trade opening on the same track (COOLDOWN_BARS is just 2) froze every
            # earlier record's window; it resumed after that trade closed and then
            # measured price action far outside the record's intended horizon,
            # inflating raw_mfe_pct/raw_mae_pct. It now runs for every track on
            # every scan, BEFORE the trade handling below, so a record that closes
            # during this very scan is picked up from the NEXT bar on (same as
            # before). Open records are never touched by it.
            # `!scan` (dry_run=True, fresh temp_state, so is_new_bar is always
            # True) must not write to the real signals_history.json, which would
            # burn one bar of every record's window per !scan.
            # A bar of the window is spent at most once per bar timestamp, even
            # if check_signals is retried before last_processed_bar_time commits.
            if not dry_run:
                _raw_key = f"{track}_raw_dec_bar"
                _raw_new_bar = is_new_bar and state.get(_raw_key) != current_bar_time
                for closed_side in ("long", "short"):
                    update_raw_outcome(ticker, timeframe, closed_side, last_close, track=track,
                                        high=last_high, low=last_low, is_new_bar=_raw_new_bar)
                if _raw_new_bar:
                    state[_raw_key] = current_bar_time

            trade = state.get(f"{track}_active_trade")
            if trade:
                _opened = int(trade.get("bar_opened_time") or 0)
                # 🆕 FIX: a MARKET entry is opened at the CLOSE of the signal bar
                # (bar_opened_time = that bar's open), but until the next bar
                # closes, that same signal bar is still "the last closed bar" on
                # every scan. Its high/low printed BEFORE the entry, so they must
                # not be tested against TP/SL (a long upper wick would close the
                # trade as a phantom "tp") nor fed into MAE/MFE (backtest starts
                # measuring from the bar AFTER the signal bar).
                _entry_bar_market = _opened > 0 and current_bar_time <= _opened
                if not _entry_bar_market:
                    update_signal_mae_mfe(ticker, timeframe, trade["side"], last_close, track=track,
                                           high=last_high, low=last_low)
                hit = None if _entry_bar_market else check_tp_sl_hit(
                    state, last_high, last_low, track, bar_time=current_bar_time,
                    ticker=ticker, tf=timeframe)
                if hit:
                    exit_price = trade["sl"] if hit == "sl" else trade["tp"]
                    close_trade(state, exit_price, hit, ticker, timeframe, track, close_time_ms=current_bar_time)
                elif (not _entry_bar_market
                      and trade.get("last_counted_bar") != current_bar_time):
                    # 🆕 FIX: bars held used to be counted via `is_new_bar`, which only
                    # flips after the whole function succeeds (last_processed_bar_time
                    # is committed at the bottom). If anything raised after this loop,
                    # every retry (~20s) counted the SAME bar again and the MAX_HOLD
                    # time-stop fired after ~20 scans instead of 20 bars. Counting per
                    # bar timestamp on the trade itself is idempotent.
                    trade["last_counted_bar"] = current_bar_time
                    bars_key = f"{track}_bars_in_trade"
                    state[bars_key] = state.get(bars_key, 0) + 1
                    if state[bars_key] >= _cfg.MAX_HOLD_BARS:
                        close_trade(state, last_close, "cancelled", ticker, timeframe, track, close_time_ms=current_bar_time)
                        logger.info(f"[TRADE] Force-closed {track.upper()}-track {trade['side'].upper()} after {_cfg.MAX_HOLD_BARS} bars")

        atr14 = calculate_atr(df, ATR_PERIOD)
        atr_pct = (atr14 / df["close"]) * 100
        chop = calculate_chop(df, CHOP_LENGTH)
        fs, fu, fl, fdir = calculate_frama(df, _cfg.FRAMA_LEN, _cfg.FRAMA_MULT)
        mfi = calculate_mfi(df, _cfg.MFI_LEN)
        # 🆕 FIX (external review, P1): mfi here is computed on the FULL
        # fetched df, which includes the still-forming last bar — but the
        # signal itself is evaluated at idx = len(df)-2 (the last CLOSED
        # bar, defined a few lines below). Training K-Means on one bar MORE
        # than what the signal is actually based on is a small but real
        # point-in-time mismatch, and it's exactly what made live diverge
        # from backtest_history()'s now-strictly-point-in-time
        # run_kmeans_mfi_rolling() (mfi.iloc[:idx+1] there vs the full
        # series here). Truncate the same way live's own signal already is.
        level_os, level_ob = run_kmeans_mfi(mfi.iloc[:len(df) - 1], _cfg.MFI_TRAINING)
        and_osc, and_sig = calculate_andean(df, _cfg.AND_LEN, _cfg.AND_SIG_LEN)
        ut_buy, ut_sell = calculate_ut_bot(df, _cfg.UT_SENSITIVITY, _cfg.UT_PERIOD, use_ha=_cfg.UT_HEIKIN_ASHI)
        # 🆕 Only computed when the filter is actually on (off by default) —
        # the rolling R/S calculation is meaningfully more expensive than the
        # other indicators here, no point paying for it unused.
        # Effective per-(ticker, tf) filter flags (auto-tuner pins, else global toggles).
        _flt_eff = current_filter_flags(ticker, timeframe)
        hurst = calculate_hurst(df, window=_cfg.HURST_WINDOW.get(timeframe, 100)) if _flt_eff["hurst"] else None

        idx = len(df) - 2
        bar_idx = idx
        bar_time = int(df["timestamp"].iloc[idx])

        close_v = float(df["close"].iloc[idx])
        open_v = float(df["open"].iloc[idx])
        atr_v = max(float(atr14.iloc[idx]), 1e-8)
        atr_pct_v = float(atr_pct.iloc[idx])
        chop_v = float(chop.iloc[idx])

        atr_ok = ATR_MIN <= atr_pct_v <= ATR_MAX
        chop_ok = chop_v < CHOP_THRESHOLD.get(timeframe, 61.8)

        # 🆕 Market shock guard: records an abnormal multi-bar move (news
        # cascade) so the bot can say WHY it is silent instead of just
        # showing FLAT. Warn-only unless SHOCK_GUARD_BLOCK_ENTRIES is on.
        # update_shock() never raises.
        market_shock = shock_guard.update_shock(
            ticker, timeframe, bar_time, df["close"].values, atr14.values, idx
        )

        frama_slope = float(fs.iloc[idx]) - float(fs.iloc[idx - 1])
        slope_long = frama_slope > 0
        slope_short = frama_slope < 0

        frama_dir_v = int(fdir.iloc[idx])
        frama_bull = frama_dir_v == 1
        frama_bear = frama_dir_v == -1

        htf_bull = htf_bias == 1
        htf_bear = htf_bias == -1

        hh10_prev = float(df["high"].iloc[max(0, idx-10):idx].max())
        ll10_prev = float(df["low"].iloc[max(0, idx-10):idx].min())
        fake_break_long = float(df["high"].iloc[idx]) > hh10_prev and close_v < hh10_prev
        fake_break_short = float(df["low"].iloc[idx]) < ll10_prev and close_v > ll10_prev

        ll5_prev = float(df["low"].iloc[max(0, idx-5):idx].min())
        hh5_prev = float(df["high"].iloc[max(0, idx-5):idx].max())
        liq_sweep_long = float(df["low"].iloc[idx]) < ll5_prev and close_v > ll5_prev and close_v > open_v
        liq_sweep_short = float(df["high"].iloc[idx]) > hh5_prev and close_v < hh5_prev and close_v < open_v

        # 🆕 Hurst exponent — direction-agnostic "regime clarity" check, a
        # second opinion alongside CHOP (see indicators.calculate_hurst).
        # Rejects both long and short signals equally when the market sits
        # close to a random walk, where neither trending nor mean-reverting
        # strategies have much statistical edge — not a trend/mean-reversion
        # split between the A/U tracks (that's a possible future refinement,
        # not what this first version does).
        hurst_ok = True
        if _flt_eff["hurst"] and hurst is not None:
            hurst_ok = _hurst_passes(float(hurst.iloc[idx]), _cfg.HURST_MODE, _cfg.HURST_MIN_DEVIATION)

        regime = "CHAOS" if atr_pct_v > ATR_MAX else "TREND" if atr_pct_v > ATR_MIN * 1.5 else "NORMAL"

        # 🆕 Market structure (POC/VA/S-R) and relative-strength context —
        # informational only at this stage: nothing thresholds on
        # calc_confidence()'s score today, and adding these two doesn't
        # change that. They only feed a couple of new, separately-labeled
        # components inside calc_confidence() below, so their real
        # contribution can be checked against actual trade outcomes later
        # instead of just trusted because they were added. Wrapped
        # defensively — neither should ever be able to break the core
        # signal pipeline if the exchange call or the calc itself hiccups.
        market_structure = None
        try:
            market_structure = get_market_structure(df, ticker, timeframe)
        except Exception as e:
            logger.warning(f"[MARKET_STRUCTURE] {ticker} {timeframe}: {e}")

        rel_strength = None
        try:
            rel_strength = await get_relative_strength(exchange, df, ticker, timeframe)
        except Exception as e:
            logger.warning(f"[RELATIVE_STRENGTH] {ticker} {timeframe}: {e}")

        # 🆕 FIX: df includes the still-forming last bar, but the signal is
        # evaluated at idx (the last CLOSED bar). volume_flow_signal_v3 reads
        # iloc[-1] — the forming bar, which right after a bar closes (exactly
        # when signals open) has only seconds of volume: rel_vol ~0.01 tripped
        # the `rel_vol < 0.5` branch of volume_leverage_adjustment_v3 and
        # halved the leverage of practically every signal ("LOW_VOL"), and the
        # OBV/delta scores were computed off a bar with ~no volume. Evaluate it
        # on closed bars only, like everything else here.
        vol_info = volume_flow_signal_v3(df.iloc[:idx + 1])
        vol_lev_reason = "no signal"

        # 🆕 FIX (external review, P1 — same reasoning as the backtest
        # fix): len(df) counts fetched bars, not valid MFI values —
        # calculate_mfi() has its own ~MFI_LEN-bar NaN warm-up before its
        # first valid value. Inert in practice today (limit=900 fetch vs.
        # MFI_TRAINING=800 leaves a comfortable margin), but the accurate
        # check costs nothing and keeps live and backtest defining "warmed
        # up" the same way instead of one being exact and the other an
        # approximation that happens to not matter yet.
        warmed_up = mfi.notna().sum() >= _cfg.MFI_TRAINING

        _checks_long = filter_checks(True, frama_dir_v, frama_slope, chop_ok, atr_ok, htf_bias,
                                     fake_break_long, liq_sweep_short, hurst_ok)
        _checks_short = filter_checks(False, frama_dir_v, frama_slope, chop_ok, atr_ok, htf_bias,
                                      fake_break_short, liq_sweep_long, hurst_ok)
        _fails_l = failing_filters(_checks_long, _flt_eff)
        _fails_s = failing_filters(_checks_short, _flt_eff)
        filter_long = not _fails_l
        filter_short = not _fails_s


        mfi_bull_sig = crossover(mfi, level_os, idx)
        mfi_bear_sig = crossunder(mfi, level_ob, idx)
        and_bull_sig = crossover2(and_osc, and_sig, idx)
        and_bear_sig = crossunder2(and_osc, and_sig, idx)

        bs_and_bull = bars_since_crossover2(and_osc, and_sig, idx, _cfg.LOOKBACK)
        bs_mfi_bull = bars_since_crossover(mfi, level_os, idx, _cfg.LOOKBACK)
        bs_and_bear = bars_since_crossunder2(and_osc, and_sig, idx, _cfg.LOOKBACK)
        bs_mfi_bear = bars_since_crossunder(mfi, level_ob, idx, _cfg.LOOKBACK)

        confirm_long_a = (mfi_bull_sig and bs_and_bull <= _cfg.LOOKBACK) or (and_bull_sig and bs_mfi_bull <= _cfg.LOOKBACK)
        confirm_short_a = (mfi_bear_sig and bs_and_bear <= _cfg.LOOKBACK) or (and_bear_sig and bs_mfi_bear <= _cfg.LOOKBACK)

        # 🆕 FIX BUG-LO005: the cooldown used to be computed via
        # bar_idx = len(df) - 2, which is recomputed on EVERY call to
        # check_signals from a freshly-fetched limit=900 window of bars —
        # meaning it's almost always the same number (~898), NOT a
        # continuously-increasing counter of elapsed bars (unlike
        # backtest_history, where idx genuinely advances through a loop over
        # history). As a result, (bar_idx - last_bar) was comparing two
        # nearly-identical positions and the cooldown fired unpredictably —
        # sometimes blocking a signal far longer than COOLDOWN_BARS,
        # sometimes releasing early, depending on random fluctuations in the
        # length of the candle window the exchange happened to return.
        # Now the cooldown is computed from the REAL bar time (bar_time, ms)
        # — independent of how many bars the exchange returned for a given
        # request, and correctly reflects the number of timeframes elapsed.
        try:
            tf_ms = int(exchange.parse_timeframe(timeframe) * 1000)
        except Exception:
            tf_ms = 3600_000  # fallback: assume a 1h timeframe if parse_timeframe isn't available

        def cooldown_ok(last_time, cd_bars=None):
            # cd_bars: set by close_trade() (longer after a full SL exit); None
            # (never closed since start / restored old snapshot) = COOLDOWN_BARS.
            bars = COOLDOWN_BARS if cd_bars is None else cd_bars
            return last_time is None or (bar_time - last_time) >= bars * tf_ms

        # 🆕 Shadow positions (entries an Entry switch blocked, tracked for
        # outcome only — see shadow.py): replay any still-unfinished ones
        # against the closed bars first, so the one-position-per-track and
        # cooldown checks further down see exits that happened this bar.
        # Never allowed to break the signal pipeline.
        if not dry_run:
            try:
                _tail = df.iloc[:idx + 1].tail(200)
                shadow.resolve_shadow_records(
                    ticker, timeframe,
                    list(zip(_tail["timestamp"].astype("int64").tolist(),
                             _tail["high"].astype(float).tolist(),
                             _tail["low"].astype(float).tolist(),
                             _tail["close"].astype(float).tolist())),
                    _tp1_moved_sl, tf_ms,
                )
            except Exception as e:
                logger.warning(f"[SHADOW] resolve failed for {ticker} {timeframe}: {e}", exc_info=True)

        a_long_cd_ok = cooldown_ok(state.get("last_a_long_time"), state.get("last_a_long_cd_bars"))
        a_short_cd_ok = cooldown_ok(state.get("last_a_short_time"), state.get("last_a_short_cd_bars"))
        u_long_cd_ok = cooldown_ok(state.get("last_u_long_time"), state.get("last_u_long_cd_bars"))
        u_short_cd_ok = cooldown_ok(state.get("last_u_short_time"), state.get("last_u_short_cd_bars"))

        a_in_pos = state["a_in_long"] or state["a_in_short"]
        u_in_pos = state["u_in_long"] or state["u_in_short"]

        # 🆕 FIX (Kimi review #1): U-track was already gated by is_new_bar
        # (the signal is checked once per new bar). A-track had no such
        # guard — confirm_long_a/confirm_short_a stay True for the whole
        # closed bar, and if open_position() rejects the attempt
        # (R:R/extreme_violation), the in_pos flag resets back to False (see
        # open_position), so on every subsequent scan (~15-60s) the bot
        # tried entering again — spamming [FILTER] skipped in the logs and
        # calling open_position redundantly on the same bar.
        # last_a_{side}_attempt_bar guarantees at most one attempt per track
        # per bar, symmetric to how is_new_bar already works for U-track.
        a_long_not_attempted  = state.get("last_a_long_attempt_bar")  != bar_time
        a_short_not_attempted = state.get("last_a_short_attempt_bar") != bar_time

        # 🆕 Filter funnel counters (filter_stats.py, shown by !filterstats):
        # for every raw trigger that fires while its track is actually free,
        # record which ENABLED filters rejected it. Counting only - the
        # decision below is made by the unchanged filter_long/filter_short.
        # Live scan only (dry_run = !scan must not skew the counters), and
        # wrapped: it must never be able to break the pipeline.
        if not dry_run:
            try:
                for _trk, _sd, _raw, _free in (
                    ("a", "long", confirm_long_a and warmed_up, not a_in_pos and a_long_cd_ok and a_long_not_attempted),
                    ("a", "short", confirm_short_a and warmed_up, not a_in_pos and a_short_cd_ok and a_short_not_attempted),
                    ("u", "long", bool(ut_buy.iloc[idx]), not u_in_pos and u_long_cd_ok and is_new_bar),
                    ("u", "short", bool(ut_sell.iloc[idx]), not u_in_pos and u_short_cd_ok and is_new_bar),
                ):
                    if _raw and _free:
                        filter_stats.record(ticker, timeframe, _trk, _sd, bar_time,
                                            _fails_l if _sd == "long" else _fails_s)
            except Exception as e:
                logger.warning(f"[FILTER_STATS] {ticker} {timeframe}: {e}")

        sig_a_long  = confirm_long_a  and filter_long  and not a_in_pos and a_long_cd_ok  and warmed_up and a_long_not_attempted
        sig_a_short = confirm_short_a and filter_short and not a_in_pos and a_short_cd_ok and warmed_up and a_short_not_attempted
        sig_u_long  = bool(ut_buy.iloc[idx])  and filter_long  and not u_in_pos and u_long_cd_ok  and is_new_bar
        sig_u_short = bool(ut_sell.iloc[idx]) and filter_short and not u_in_pos and u_short_cd_ok and is_new_bar

        # 🆕 Optional hard stop during a market shock (off by default).
        if market_shock and _cfg.SHOCK_GUARD_BLOCK_ENTRIES:
            if any((sig_a_long, sig_a_short, sig_u_long, sig_u_short)):
                logger.info(
                    f"[SHOCK] {ticker} {timeframe}: entries blocked during market shock "
                    f"({market_shock['move_pct']:+.2f}% = {market_shock['move_atr']}x ATR)"
                )
            sig_a_long = sig_a_short = sig_u_long = sig_u_short = False

        # 🆕 Per-track/side entry switches (Settings → "Entry switches", see
        # ENTRY_BLOCK in config.py; a per pair/timeframe override wins over the
        # global mode). Applied BEFORE the in_long/in_short flags
        # are set below, so a blocked signal leaves no state behind.
        # A-track confirmations stay True for the whole closed bar, so the
        # attempt-bar mark (same one open_position's caller sets) keeps the
        # skip to one log line per bar instead of one per scan cycle.
        #
        # A blocked signal is not forgotten: it is collected in
        # _entry_blocked and, further down (once calc_confidence exists),
        # run through open_position as a dry run and stored as a shadow
        # record (shadow.py) so its outcome can still be measured.
        _entry_blocked: List[Tuple[str, str]] = []
        if sig_a_long and _cfg.is_entry_blocked("a", "long", regime, ticker, timeframe):
            logger.info(f"[ENTRY_BLOCK] {ticker} {timeframe} A-LONG skipped — switched off for regime={regime}")
            sig_a_long = False
            _entry_blocked.append(("a", "long"))
            if not dry_run:
                state["last_a_long_attempt_bar"] = bar_time
        if sig_a_short and _cfg.is_entry_blocked("a", "short", regime, ticker, timeframe):
            logger.info(f"[ENTRY_BLOCK] {ticker} {timeframe} A-SHORT skipped — switched off for regime={regime}")
            sig_a_short = False
            _entry_blocked.append(("a", "short"))
            if not dry_run:
                state["last_a_short_attempt_bar"] = bar_time
        if sig_u_long and _cfg.is_entry_blocked("u", "long", regime, ticker, timeframe):
            logger.info(f"[ENTRY_BLOCK] {ticker} {timeframe} U-LONG skipped — switched off for regime={regime}")
            sig_u_long = False
            _entry_blocked.append(("u", "long"))
        if sig_u_short and _cfg.is_entry_blocked("u", "short", regime, ticker, timeframe):
            logger.info(f"[ENTRY_BLOCK] {ticker} {timeframe} U-SHORT skipped — switched off for regime={regime}")
            sig_u_short = False
            _entry_blocked.append(("u", "short"))

        # 🆕 Low-volume (thin-liquidity) gate (config.VOLUME_GATE, volume_gate.py).
        # Same mechanics as the Entry switches above - a blocked signal opens
        # nothing, sets no in_long/in_short flag and no cooldown, and goes to the
        # shadow path with blocked_by="low_volume" so its outcome stays
        # measurable. Evaluated only when a signal is actually about to open
        # (cheap: one median over the baseline window), after the Entry switches
        # so a signal already blocked there is not counted twice. Wrapped: a
        # failure here must fail OPEN (never block) and never break the scan.
        _vol_blocked: Dict[Tuple[str, str], Optional[float]] = {}
        _vmetric = _cfg.VOLUME_GATE["metric"]
        if _cfg.VOLUME_GATE["enabled"] and (sig_a_long or sig_a_short or sig_u_long or sig_u_short):
            try:
                _vmetric, _vthr = _cfg.volume_gate_rule(ticker, timeframe)
                if _vthr > 0:
                    _vratio = volume_gate.metric_at(df, idx, tf_ms, _cfg.VOLUME_GATE["baseline_days"], _vmetric)
                    if not volume_gate.passes(_vratio, _vthr):
                        for _trk, _sd, _active in (
                            ("a", "long", sig_a_long), ("a", "short", sig_a_short),
                            ("u", "long", sig_u_long), ("u", "short", sig_u_short),
                        ):
                            if not _active:
                                continue
                            logger.info(
                                f"[VOLUME_GATE] {ticker} {timeframe} {_trk.upper()}-{_sd.upper()} skipped — "
                                f"volume [{_vmetric}] {_vratio:.2f} < {_vthr:.2f} (thin liquidity)"
                            )
                            _entry_blocked.append((_trk, _sd))
                            _vol_blocked[(_trk, _sd)] = _vratio
                            if (_trk, _sd) == ("a", "long"):
                                sig_a_long = False
                                if not dry_run:
                                    state["last_a_long_attempt_bar"] = bar_time
                            elif (_trk, _sd) == ("a", "short"):
                                sig_a_short = False
                                if not dry_run:
                                    state["last_a_short_attempt_bar"] = bar_time
                            elif (_trk, _sd) == ("u", "long"):
                                sig_u_long = False
                            else:
                                sig_u_short = False
            except Exception as e:
                logger.warning(f"[VOLUME_GATE] {ticker} {timeframe}: gate check failed, letting the signal through: {e}")

        # Track flags are only set on an actual open (not dry_run), and ALWAYS
        # together with active_trade, so they never get out of sync.
        # 🆕 FIX BUG-LO006: last_{track}_{side}_bar/_time (cooldown) are no
        # longer written here — they used to be armed here, BEFORE
        # open_position, so even an attempt rejected there
        # (R:R/extreme_violation) already blocked the next COOLDOWN_BARS
        # bars. Now the cooldown is only armed inside open_position, at the
        # point of actually opening the trade.
        if not dry_run:
            if sig_a_long:
                state["a_in_long"] = True
                state["a_in_short"] = False
            if sig_a_short:
                state["a_in_short"] = True
                state["a_in_long"] = False
            if sig_u_long:
                state["u_in_long"] = True
                state["u_in_short"] = False
            if sig_u_short:
                state["u_in_short"] = True
                state["u_in_long"] = False

        # 🆕 NOTE: sugg_lev here is a rough informational estimate (from the
        # FRAMA channel width), used only as a fallback value when there's no
        # signal (the function's return) and for regime logging. The real
        # leverage for each opened position is now computed INSIDE
        # open_position from the actual adaptive SL (see the fix there) —
        # this estimate has no effect on it.
        frama_sl_long = max(1.0, min(3.5, abs(close_v - float(fl.iloc[idx])) / atr_v))
        frama_sl_short = max(1.0, min(3.5, abs(float(fu.iloc[idx]) - close_v) / atr_v))
        sugg_sl = frama_sl_long if (sig_a_long or sig_u_long) else frama_sl_short
        sugg_lev = max(1, min(MAX_ALLOWED_LEV, int(_cfg.TARGET_RISK_DEP / max(sugg_sl, 0.1))))

        if regime == "CHAOS":
            sugg_lev = max(1, int(sugg_lev * 0.5))
        if regime == "TREND":
            sugg_lev = min(MAX_ALLOWED_LEV, int(sugg_lev * 1.2))

        oc_bias_long  = 0
        oc_bias_short = 0
        oc_lev_delta  = 0

        if onchain_bias and ONCHAIN_ENABLED:
            oc_bias_long      = onchain_bias.get("bias_long",      0)
            oc_bias_short     = onchain_bias.get("bias_short",     0)
            oc_lev_delta      = onchain_bias.get("lev_delta",      0)

        def calc_confidence(is_long: bool) -> Tuple[int, Dict[str, float]]:
            """Returns (final_score, components). Components are logged into
            the signal history (add_signal_record's confidence_components
            param) instead of only being folded into the score, so a new
            component's real contribution can be checked against actual
            trade outcomes later — rather than assumed to help just because
            it was added (external review).

            Still purely informational at this stage: nothing gates trade
            entry on this score today, this function only decides what
            gets displayed/logged.
            """
            components: Dict[str, float] = {
                "regime_chop": 20 if chop_ok else 0,
                "regime_atr": 20 if atr_ok else 0,
                "frama": 15 if (frama_bull if is_long else frama_bear) else 0,
            }
            a_sig = sig_a_long if is_long else sig_a_short
            u_sig = sig_u_long if is_long else sig_u_short
            components["signal_confluence"] = 25 if (a_sig and u_sig) else 10 if (a_sig or u_sig) else 0
            components["htf_bias"] = 20 if (htf_bull if is_long else htf_bear) else 0
            components["onchain_bias"] = oc_bias_long if is_long else oc_bias_short

            # 🆕 New components (external review) — deliberately kept small
            # and separate from the core confirmations above: until real
            # outcomes show whether they carry information, they should be
            # able to nudge a borderline signal, not dominate one the way
            # an equal-weight "+1 per extra confirmation" would risk doing
            # with several correlated confirmations already in play.
            # 🆕 (external review, component-backtest): factored into
            # _rs_vp_components() so backtest_history()'s point-in-time
            # equivalent scores these two exactly the same way live does —
            # one implementation, not two that could quietly drift apart.
            components.update(_rs_vp_components(is_long, rel_strength, market_structure))

            # relative_strength / volume_profile are always recorded (components dict), but only
            # count towards the displayed score while config.COMPONENTS_IN_SCORE is on
            score = max(0, min(100, sum(v for k, v in components.items()
                                        if _cfg.COMPONENTS_IN_SCORE or k not in ("relative_strength", "volume_profile"))))
            return score, components

        # Signal-scan schedule (Settings → Scan schedule): on an unticked weekday / a NYSE holiday NO new
        # signal opens and no shadow record is captured. Live scan only; open trades are managed as usual.
        _scan_off = None
        if not dry_run:
            import market_hours
            _scan_off = market_hours.schedule_block_reason(_cfg.SCAN_DAYS, _cfg.SCAN_SKIP_HOLIDAYS)

        async def _safe_open_position(track: str, side: str):
            """Wraps open_position with exception safety (Kimi review #2).
            state["{track}_in_long/short"] is already set True above, before
            open_position is called — open_position itself resets it back to
            False on an explicit rejection (R:R < MIN_RR, extreme_violation),
            but NOT on an exception (e.g. if calculate_combined_tp or
            apply_onchain_with_safety raise). Without this wrapper, such an
            exception would escape to check_signals' outer try/except, the
            flag would stay True forever, and the track would silently be
            blocked until the container restarted."""
            in_long_key = f"{track}_in_long"
            in_short_key = f"{track}_in_short"
            if _scan_off:
                logger.info(f"[SCHEDULE] {ticker} {timeframe} {track.upper()}-{side.upper()} signal ignored — {_scan_off} (scan schedule)")
                state[in_long_key] = False
                state[in_short_key] = False
                return None
            # Live only: the forming bar (the row after the signal bar). Only used when it
            # is really newer than the signal bar — never a stale or missing row.
            try:
                forming_bar = None
                if not dry_run and len(df) > idx + 1 and int(df["timestamp"].iloc[idx + 1]) > int(df["timestamp"].iloc[idx]):
                    forming_bar = (float(df["low"].iloc[idx + 1]), float(df["high"].iloc[idx + 1]))
                return await open_position(state, track, side, close_v, fs, fu, fl, atr14, df, idx,
                                            ticker, timeframe, regime, vol_info, oc_lev_delta, onchain_bias, dry_run,
                                            calc_confidence, MIN_RR, spread_info=spread_info,
                                            market_structure=market_structure, forming_bar=forming_bar)
            except Exception as e:
                logger.error(f"[OPEN_POSITION] {ticker} {timeframe} {track.upper()}-{side.upper()} failed: {e}", exc_info=True)
                if not dry_run:
                    state[in_long_key] = False
                    state[in_short_key] = False
                return None

        signals = []
        MIN_RR = _cfg.MIN_RR

        # --- A-track LONG ---
        if sig_a_long:
            sig = await _safe_open_position("a", "long")
            # BUGFIX: this write was unconditional, so a dry_run call (e.g.
            # !scan) permanently committed last_a_long_attempt_bar into the
            # real live state — silently consuming that bar's live A-track
            # attempt without ever opening a position for it.
            if not dry_run:
                state["last_a_long_attempt_bar"] = bar_time
            if sig:
                signals.append(sig)
            else:
                sig_a_long = False

        # --- U-track LONG ---
        if sig_u_long:
            sig = await _safe_open_position("u", "long")
            if sig:
                signals.append(sig)
            else:
                sig_u_long = False

        # --- A-track SHORT ---
        if sig_a_short:
            sig = await _safe_open_position("a", "short")
            # BUGFIX: same dry_run leak as A-track LONG above.
            if not dry_run:
                state["last_a_short_attempt_bar"] = bar_time
            if sig:
                signals.append(sig)
            else:
                sig_a_short = False

        # --- U-track SHORT ---
        if sig_u_short:
            sig = await _safe_open_position("u", "short")
            if sig:
                signals.append(sig)
            else:
                sig_u_short = False

        # 🆕 Shadow capture for entries an Entry switch blocked (see
        # shadow.py). The signal flags were zeroed above so a blocked signal
        # can't open a real trade or count toward a REAL trade's confluence;
        # for the shadow run only, the flag is switched back on so its own
        # confidence_components read exactly as a live signal's would.
        # Live scan only, and wrapped: shadow tracking must never be able to
        # break the real pipeline.
        if _entry_blocked and not dry_run and not _scan_off:
            def _set_sig(trk: str, sd: str, val: bool):
                nonlocal sig_a_long, sig_a_short, sig_u_long, sig_u_short
                if (trk, sd) == ("a", "long"):
                    sig_a_long = val
                elif (trk, sd) == ("a", "short"):
                    sig_a_short = val
                elif (trk, sd) == ("u", "long"):
                    sig_u_long = val
                else:
                    sig_u_short = val

            for _trk, _sd in _entry_blocked:
                try:
                    if not shadow.shadow_gate_ok(ticker, timeframe, _trk, _sd, bar_time, tf_ms):
                        continue
                    _set_sig(_trk, _sd, True)
                    try:
                        _shadow_sig = await open_position(
                            {}, _trk, _sd, close_v, fs, fu, fl, atr14, df, idx,
                            ticker, timeframe, regime, vol_info, oc_lev_delta, onchain_bias, True,
                            calc_confidence, MIN_RR, spread_info=spread_info,
                            market_structure=market_structure,
                        )
                        if _shadow_sig:
                            _, _shadow_comps = calc_confidence(_sd == "long")
                            # tuple layout: see open_position's return — [6]=sl, [7]=tp2, [8]=tp1
                            shadow.add_shadow_record(
                                ticker, timeframe, _sd, _trk, regime, close_v,
                                _shadow_sig[6], _shadow_sig[8], _shadow_sig[7],
                                bar_time, _shadow_comps,
                                blocked_by="low_volume" if (_trk, _sd) in _vol_blocked else "entry_switch",
                                vol_ratio=volume_gate.ratio_or_none(_vol_blocked.get((_trk, _sd))),
                                vol_metric=_vmetric if (_trk, _sd) in _vol_blocked else None,
                            )
                    finally:
                        _set_sig(_trk, _sd, False)
                except Exception as e:
                    logger.warning(f"[SHADOW] capture failed for {ticker} {timeframe} {_trk.upper()}-{_sd.upper()}: {e}", exc_info=True)

        # 🆕 FIX (external review): commit point for last_processed_bar_time
        # — see the comment where is_new_bar was computed above for why
        # this moved from immediately-after-read to immediately-before the
        # only successful return in this function.
        # BUGFIX: this write was unconditional, so a dry_run call (e.g.
        # !scan) permanently advanced the real live last_processed_bar_time
        # — silently consuming that bar's live U-track opportunity
        # (gated on is_new_bar) without ever opening a position for it.
        if not dry_run:
            state["last_processed_bar_time"] = current_bar_time
        return signals, bar_time, regime, sugg_lev

    except Exception as e:
        logger.error(f"check_signals({ticker}, {timeframe}): {e}", exc_info=True)
        return [], None, "ERROR", 1

# =====================================================================
# 🔙  BACKTEST
# =====================================================================

def _candles_db_bars(exchange: ccxt.Exchange, ticker: str, tf: str, num_bars: int, page_limit: int = 1000) -> Optional[list]:
    """Simulation candles from the local database + an exchange tail - see candles.bars_with_tail
    (None = the database cannot serve this request, fetch everything from the exchange)."""
    return candles.bars_with_tail(exchange, ticker, tf, num_bars, page_limit)


def _fetch_ohlcv_paginated(exchange: ccxt.Exchange, ticker: str, tf: str, num_bars: int, page_limit: int = 1000) -> list:
    """Candles for simulations: from the local candle database when it can serve the request
    (see _candles_db_bars), otherwise straight from the exchange (_fetch_ohlcv_from_exchange)."""
    bars = _candles_db_bars(exchange, ticker, tf, num_bars, page_limit)
    if bars is not None:
        return bars
    return _fetch_ohlcv_from_exchange(exchange, ticker, tf, num_bars, page_limit)


def _fetch_htf_bars(exchange: ccxt.Exchange, ticker: str, tf: str, htf: str, num_bars: int) -> list:
    """Higher-timeframe bars covering a whole simulation of `num_bars` bars of `tf`, plus a
    warm-up for the HTF FRAMA. (Before v5.1.0 this was a single request, which Gate caps at
    ~999 bars - so on long runs only the newest part of the window had an HTF bias and every
    older bar saw a neutral one.)"""
    tf_ms = exchange.parse_timeframe(tf) * 1000
    htf_ms = exchange.parse_timeframe(htf) * 1000
    need = -(-int(num_bars) * tf_ms // htf_ms) + 150 if htf_ms > tf_ms else int(num_bars)
    return _fetch_ohlcv_paginated(exchange, ticker, htf, max(need, 200))


def _fetch_ohlcv_from_exchange(exchange: ccxt.Exchange, ticker: str, tf: str, num_bars: int, page_limit: int = 1000) -> list:
    """Fetches up to num_bars candles, paginating backward in time.

    🆕 (external review, TP1-mode comparison): backtest_history() used to
    make a single exchange.fetch_ohlcv(ticker, tf, limit=num_bars) call —
    Gate.io caps how many candles it returns per request regardless of
    what limit asks for, and ccxt has no way to know that in advance — it
    just hands back whatever the exchange gave it, no error, no warning.
    Walking `since` forward in page_limit-sized chunks from num_bars back
    is the standard ccxt pattern for getting more history than one call
    allows.

    🆕 FIX (external review, real-run follow-up): this used to stop as
    soon as a page came back shorter than page_limit, assuming that meant
    "caught up to now" — but Gate.io's actual per-request cap turned out
    to be 999, not the assumed round 1000, so EVERY page was "shorter than
    page_limit" and the loop exited after page 1 every time, regardless of
    how much more history actually existed (confirmed: requesting both
    3000 and 6000 bars silently came back with the same ~999). Stopping
    now only once `since` has genuinely caught up to "now" (within one bar
    duration) — not by guessing the exchange's exact per-call limit.
    """
    tf_ms = exchange.parse_timeframe(tf) * 1000
    now_ms = exchange.milliseconds()
    # 🆕 FIX: `now - num_bars * tf` is not a bar boundary, so the first bar
    # whose open is >= that moment is the NEXT one - every request came back
    # exactly one bar short (5999 of 6000) and tripped the "got fewer bars than
    # requested" warning in every run. Anchor on the open of the bar we want
    # first: with the still-forming bar included, that is num_bars bars.
    since = (now_ms // tf_ms - num_bars + 1) * tf_ms

    all_bars = []
    while len(all_bars) < num_bars:
        chunk = exchange.fetch_ohlcv(ticker, tf, since=since, limit=min(page_limit, num_bars - len(all_bars)))
        if not chunk:
            break
        all_bars.extend(chunk)
        next_since = chunk[-1][0] + tf_ms
        if next_since <= since:
            break  # no forward progress — exchange quirk, stop rather than loop forever
        since = next_since
        if since >= now_ms - tf_ms:
            break  # genuinely caught up to "now", not just "this page was a bit short"

    # Pagination pages can overlap by one bar at the boundary — dedup by
    # timestamp and keep only the most recent num_bars, sorted ascending
    # (the order every caller of this function already assumes).
    seen = set()
    deduped = []
    for bar in all_bars:
        if bar[0] not in seen:
            seen.add(bar[0])
            deduped.append(bar)
    deduped.sort(key=lambda b: b[0])
    return deduped[-num_bars:] if len(deduped) > num_bars else deduped


# Indicator parameters the optimizer may vary: key -> (cast, low, high, step).
# Ranges are the practical neighbourhood of the defaults and stay inside the hard
# bounds web_api.py enforces for the Settings page (FRAMA_LEN must be even there).
# CHOP_LENGTH / ATR_PERIOD are plain constants in config (no Settings entry), so they
# are accepted as overrides but not searched.
INDICATOR_SPACE: Dict[str, tuple] = {
    "FRAMA_LEN": (int, 10, 40, 2),
    "FRAMA_MULT": (float, 1.0, 3.5, 0.1),
    "MFI_LEN": (int, 4, 20, 1),
    "AND_LEN": (int, 10, 40, 1),
    "AND_SIG_LEN": (int, 3, 12, 1),
    "UT_SENSITIVITY": (float, 0.5, 3.0, 0.25),
    "UT_PERIOD": (int, 5, 20, 1),
}


def indicator_params(overrides: Optional[Dict[str, float]] = None) -> Dict[str, float]:
    """The live indicator parameters (read at call time), with `overrides` on top.
    Unknown keys and non-numbers are ignored; the result is a fresh dict, config is untouched."""
    out: Dict[str, float] = {k: getattr(_cfg, k) for k in INDICATOR_SPACE}
    out["CHOP_LENGTH"] = CHOP_LENGTH
    out["ATR_PERIOD"] = ATR_PERIOD
    for k, v in (overrides or {}).items():
        if k in out and isinstance(v, (int, float)) and not isinstance(v, bool):
            out[k] = INDICATOR_SPACE[k][0](v) if k in INDICATOR_SPACE else int(v)
    return out


def backtest_history(
    exchange: ccxt.Exchange,
    ticker: str,
    tf: str,
    num_bars: int = 3000,
    tracks: tuple = _cfg.TRACKS,
    tp1_sl_fraction: Optional[float] = None,
    dry_run: bool = False,
    df: Optional[pd.DataFrame] = None,
    compute_confidence: bool = False,
    benchmark_df: Optional[pd.DataFrame] = None,
    htf_df: Optional[pd.DataFrame] = None,
    filter_overrides: Optional[Dict[str, bool]] = None,
    collect_stats: bool = False,
    trigger_table: bool = False,
    indicator_overrides: Optional[Dict[str, float]] = None,
    volume_baseline_days: Optional[float] = None,
    collect_records: bool = False,
    collect_series: bool = False,
):
    """Backtest for accumulating signal history.

    collect_series - trigger_table only: "__stats__" also gets "series", the per-bar
    numpy arrays of everything the entry decision looked at (OHLC, FRAMA line and
    direction, MFI and its rolling K-Means levels, Andean oscillator and signal, UT Bot
    buy/sell events, Hurst, CHOP, ATR, HTF bias, volume). run_autopsy() uses them to describe
    what the indicators showed at a losing signal or a missed reversal. Off by default:
    it only adds payload.

    collect_records - dry_run + collect_stats only, not with trigger_table: every
    entry of history["__stats__"]["trades"] also carries "ts" (the signal bar's
    open, ms) and "rec" (the full history record exactly as a real run would have
    stored it), and "__stats__" gets "coverage" - the bar timestamps the
    simulation really evaluated. run_history_reconcile() compares those with the
    stored history. Off by default: it only adds payload.

    volume_baseline_days - trigger_table only: baseline window of the low-volume
    gate's metrics (volume_gate.py) recorded on every trigger as "vm" {metric: value}
    ("vol_ratio" = the bar metric, kept for old callers; plus the
    bar time as "ts"). None = config.VOLUME_GATE["baseline_days"]. Passed explicitly
    so a long-lived sim worker never works from a stale copy of the setting. The
    gate itself is NOT applied in the backtest (like ENTRY_BLOCK); the table only
    carries the ratio so run_volume_autotune() can replay any threshold.

    indicator_overrides - {INDICATOR_KEY: value} for any key of INDICATOR_SPACE
    (FRAMA_LEN, FRAMA_MULT, MFI_LEN, AND_LEN, AND_SIG_LEN, UT_SENSITIVITY,
    UT_PERIOD, CHOP_LENGTH, ATR_PERIOD); applied to THIS run only, through local
    variables - config is never touched (same contract as filter_overrides, and
    for the same reason: SIM_WORKERS=1 runs the backtest inside the live
    process). The HTF-bias FRAMA deliberately keeps the GLOBAL FRAMA_LEN/MULT,
    exactly like live get_htf_bias(), so a candidate only changes the entry
    timeframe's own indicators. None = the live values.

    trigger_table - dry_run + collect_stats only: evaluates EVERY raw trigger
    (ignoring filters and the one-position-per-track rule) and records, per
    trigger, its bar index, exit bar and the full list of filters that would
    reject it. replay_filter_set() then reproduces the exact result of any
    filter set from that table without re-running the backtest (trade outcomes
    don't depend on the filter set - only which triggers get taken does).

    filter_overrides — {filter_key: enabled} for any of FILTER_KEYS; applied to
    THIS run only (a local copy of the flags - config is never touched, which
    matters when SIM_WORKERS=1 runs the backtest inside the live process).
    Used by run_filter_ablation() (!filtersim). None = the live toggles.

    collect_stats — dry_run only: adds history["__stats__"] =
    {"funnel": {...}, "trades": [...]} to the returned history. "funnel" counts,
    per track/side, how often the raw trigger fired while the track was free and
    which enabled filters rejected it; "trades" lists EVERY simulated trade
    (history itself keeps only the last SIGNAL_HISTORY_LIMIT*3 per side).
    Remove the "__stats__" key before treating the dict as ticker history.

    tracks — restrict which track(s) get simulated (default: all of them).
    Use this to backfill just one track (e.g. tracks=("u",)) on a
    ticker/tf that already has history for the others — running the full,
    unrestricted backtest again on an already-populated ticker/tf would
    duplicate every existing A/U record (see startup_sequence's comment on
    this in bot.py).

    tp1_sl_fraction — 🆕 (external review, TP1-mode comparison): overrides
    config.TP1_SL_FRACTION for this one backtest run only (see
    _tp1_moved_sl()'s fraction param). None (the default) uses the live
    config, exactly as before this parameter existed.

    dry_run — 🆕 (external review, TP1-mode comparison): when True, this
    function does NOT call load_signals_history()/save_signals_history()
    at all — it starts from an empty, isolated history dict and never
    touches the real signals_history.json, so it's safe to call more than
    once (e.g. once per tp1_sl_fraction value) without duplicating or
    corrupting production data the way a second normal run on an
    already-populated ticker/tf would. See discord_commands.py's
    tp1sim_cmd (!tp1sim), which is the only caller that sets this to True
    today.

    df — 🆕 (external review, TP1-mode comparison): pass an already-fetched
    OHLCV dataframe to skip fetching entirely and simulate directly on it.
    tp1sim_cmd uses this to fetch each ticker/tf's history ONCE (via
    _fetch_ohlcv_paginated()) and reuse it across all 4 tp1_sl_fraction
    runs, instead of re-fetching (now paginated, so potentially several
    requests) four times for identical data. None (the default) fetches
    internally exactly as before this parameter existed.

    compute_confidence — 🆕 (external review, component-backtest): when
    True, also computes and persists confidence_components on every
    record — the same relative_strength/volume_profile/regime/htf/
    confluence breakdown calc_confidence() builds live (see
    _rs_vp_components(), shared between both), reconstructed point-in-time
    at each simulated entry instead of waiting for live signals to
    accumulate it. Costs an extra benchmark (BTC) OHLCV fetch and a
    get_market_structure()/calc_relative_strength() call per triggered
    signal — off by default so every existing caller (including
    tp1sim_cmd's 4 fraction runs, which don't need this) keeps its current
    performance. onchain_bias has no historical equivalent (it's a live
    API read of current sentiment, not a point-in-time queryable series)
    and is simply omitted from the dict rather than guessed at — a
    consumer checking `"onchain_bias" in components` can tell backtest-
    sourced records apart from live ones for that reason alone.

    benchmark_df / htf_df — pre-fetched OHLCV for the relative-strength
    benchmark (BTC, only used when compute_confidence=True) and for the
    HTF-bias timeframe. When given, nothing is fetched for them. Together
    with df this makes the whole call network-free, which is what lets
    sim_pool.py run it in a separate worker process (exchange=None there).
    None (the default) fetches through `exchange` exactly as before.

    Returns signals_found (int) when dry_run=False — unchanged from
    before this parameter existed, every existing caller keeps working
    exactly as before. Returns (signals_found, history, bars_fetched) when
    dry_run=True — bars_fetched is the ACTUAL number of candles used,
    which can be less than num_bars asked for if that much history isn't
    available at all (rare) — so the caller can tell "ran on the full
    requested window" apart from "fewer bars existed" instead of just
    assuming num_bars was honored. When df is passed in, bars_fetched is
    simply len(df).
    """
    logger.info(f"[BACKTEST] Starting {ticker} {tf} ({num_bars} bars, tracks={tracks}"
                f"{f', tp1_sl_fraction={tp1_sl_fraction}' if tp1_sl_fraction is not None else ''}"
                f"{', dry_run' if dry_run else ''}{', reusing pre-fetched df' if df is not None else ''})...")

    bars_fetched = 0  # so the exception handler below can safely report 0 if the fetch itself never completed
    try:
        if df is not None:
            bars_fetched = len(df)
            if not validate_dataframe(df, 100):
                return (0, {}, bars_fetched) if dry_run else 0
        else:
            # 🆕 FIX (external review, TP1-mode comparison): this used to be
            # a single exchange.fetch_ohlcv(ticker, tf, limit=num_bars) call
            # — Gate.io caps candles per request well below num_bars
            # (confirmed empirically: requesting 3000 or 6000 both silently
            # returned exactly 1000), and ccxt has no way to surface that as
            # an error, it just hands back whatever it got. Paginating via
            # _fetch_ohlcv_paginated() actually reaches num_bars when that
            # much history exists, instead of silently capping at whatever
            # the exchange's own per-request limit happens to be.
            bars = _fetch_ohlcv_paginated(exchange, ticker, tf, num_bars)
            bars_fetched = len(bars)
            if not bars or len(bars) < 100:
                logger.warning(f"[BACKTEST] Not enough bars for {ticker} {tf}")
                return (0, {}, bars_fetched) if dry_run else 0
            if bars_fetched < num_bars:
                logger.warning(
                    f"[BACKTEST] {ticker} {tf}: requested {num_bars} bars, got {bars_fetched} "
                    f"(that may be all the history the exchange has for this pair/timeframe)"
                )

            df = parse_ohlcv(bars)
            if not validate_dataframe(df, 100):
                return (0, {}, bars_fetched) if dry_run else 0

        # 🆕 (external review, component-backtest): point-in-time relative
        # strength needs the benchmark's (BTC) OHLCV for the same window,
        # fetched ONCE here rather than per-bar. Aligned by timestamp (not
        # position) the same way relative_strength.get_relative_strength()
        # aligns live — the two series were fetched independently and can
        # have off-by-one differences at the edges even on the same
        # exchange/timeframe. self-excluded when ticker IS the benchmark
        # itself (see default_benchmark_for()), same as live. Only done at
        # all when compute_confidence=True — see that param's docstring.
        rs_merged = None
        rs_ts_to_pos = {}
        if compute_confidence:
            benchmark_ticker = default_benchmark_for(ticker)
            if benchmark_ticker is not None:
                try:
                    _bench_df = benchmark_df
                    if _bench_df is None:
                        benchmark_bars = _fetch_ohlcv_paginated(exchange, benchmark_ticker, tf, bars_fetched)
                        if benchmark_bars and len(benchmark_bars) >= 30:
                            _bench_df = parse_ohlcv(benchmark_bars)
                    if _bench_df is not None and len(_bench_df) >= 30:
                        rs_merged = pd.merge(
                            df[["timestamp", "close"]].rename(columns={"close": "asset_close"}),
                            _bench_df[["timestamp", "close"]].rename(columns={"close": "benchmark_close"}),
                            on="timestamp", how="inner",
                        ).sort_values("timestamp").reset_index(drop=True)
                        rs_ts_to_pos = {int(ts): i for i, ts in enumerate(rs_merged["timestamp"])}
                except Exception as e:
                    logger.warning(f"[BACKTEST] {ticker} {tf}: relative-strength benchmark fetch failed: {e}")

        _ind = indicator_params(indicator_overrides)
        atr14 = calculate_atr(df, _ind["ATR_PERIOD"])
        atr_pct = (atr14 / df["close"]) * 100
        chop = calculate_chop(df, _ind["CHOP_LENGTH"])
        fs, fu, fl, fdir = calculate_frama(df, _ind["FRAMA_LEN"], _ind["FRAMA_MULT"])
        mfi = calculate_mfi(df, _ind["MFI_LEN"])
        # 🆕 FIX (external review, P1): warmed_up_bt below used to compare
        # `idx` directly against MFI_TRAINING, but calculate_mfi() itself
        # has its own NaN warm-up (MFI_LEN bars, ~7-8 by default) before its
        # first valid value — so at idx == MFI_TRAINING there are actually
        # only MFI_TRAINING - MFI_LEN(-ish) valid MFI values, not
        # MFI_TRAINING of them. A-track was becoming eligible a handful of
        # bars (empirically ~6 with the default MFI_LEN=8) before
        # run_kmeans_mfi_rolling actually had a full training window to
        # draw from. Track the real cumulative count of valid MFI values
        # instead of assuming idx itself is that count.
        mfi_valid_cumcount = mfi.notna().cumsum()
        # 🆕 FIX (external review, P0): rolling/point-in-time version, not
        # the plain run_kmeans_mfi() live uses — see
        # run_kmeans_mfi_rolling's docstring. A single upfront call here
        # used to train OS/OB on the LAST training_size bars of the whole
        # backtest and apply that to every historical bar, including ones
        # from long before that training window existed — level_os/level_ob
        # are now per-bar Series instead of fixed scalars; crossover() and
        # friends already handle either.
        level_os, level_ob = run_kmeans_mfi_rolling(mfi, _cfg.MFI_TRAINING)
        and_osc, and_sig = calculate_andean(df, _ind["AND_LEN"], _ind["AND_SIG_LEN"])
        ut_buy, ut_sell = calculate_ut_bot(df, _ind["UT_SENSITIVITY"], _ind["UT_PERIOD"], use_ha=_cfg.UT_HEIKIN_ASHI)
        # 🆕 Always computed here (unlike check_signals, not gated behind the
        # toggle) — backtest_history is a one-off run, not a per-scan cost
        # concern, and needs to match live's filter logic for calibration
        # consistency regardless of whether the toggle happens to be on right now.
        hurst = calculate_hurst(df, window=_cfg.HURST_WINDOW.get(tf, 100))

        htf = _cfg.htf_for(tf)  # per trading timeframe, exactly like live get_htf_bias()
        htf_bias_arr = np.zeros(len(df))

        try:
            df_htf = htf_df
            if df_htf is None and exchange is not None:
                htf_bars = _fetch_htf_bars(exchange, ticker, tf, htf, num_bars)
                if htf_bars and len(htf_bars) >= 100:
                    df_htf = parse_ohlcv(htf_bars)
            if df_htf is not None and len(df_htf) >= 100:
                if validate_dataframe(df_htf, 50):
                    fs_htf, fu_htf, fl_htf, fdir_htf = calculate_frama(df_htf, _cfg.FRAMA_LEN, _cfg.FRAMA_MULT)
                    ltf_times = df["timestamp"].values
                    htf_times = df_htf["timestamp"].values
                    # 🆕 FIX (external review, P0): OHLCV timestamps mark a
                    # candle's OPEN, not its close. The old condition
                    # (`htf_times[htf_idx+1] <= ltf_times[i]`) only checked
                    # that the HTF candle had STARTED by the ltf bar's time —
                    # not that it had CLOSED. For ltf=13:00 with htf=4h, the
                    # 12:00-16:00 HTF candle's open (12:00) satisfies that
                    # check, but its close price reflects the market at
                    # 16:00 — three hours in this historical bar's future.
                    # Live's get_htf_bias() doesn't have this problem (it
                    # always reads .iloc[-2], the last candle a fresh fetch
                    # confirms is actually closed) — this brings backtest in
                    # line with that by requiring the HTF candle's open +
                    # its own duration (observed directly from the fetched
                    # data, not assumed from the timeframe string) to be
                    # <= the ltf bar's time before using it.
                    htf_duration_ms = (htf_times[1] - htf_times[0]) if len(htf_times) > 1 else 0
                    htf_idx = 0
                    for i in range(len(df)):
                        if htf_times[0] + htf_duration_ms > ltf_times[i]:
                            htf_bias_arr[i] = 0
                            continue
                        while htf_idx + 1 < len(htf_times) and htf_times[htf_idx + 1] + htf_duration_ms <= ltf_times[i]:
                            htf_idx += 1
                        if htf_idx >= _cfg.FRAMA_LEN * 2:
                            htf_close = float(df_htf["close"].iloc[htf_idx])
                            htf_frama_val = float(fs_htf.iloc[htf_idx])
                            # BUGFIX BUG-ME003: FRAMA can return NaN for the first ~22 bars.
                            # htf_close > NaN = False (IEEE 754) → bias = -1 (bear) instead of 0 (neutral).
                            # This creates a false bearish bias and distorts backtest stats.
                            if np.isnan(htf_frama_val):
                                htf_bias_arr[i] = 0
                            else:
                                htf_bias_arr[i] = 1 if htf_close > htf_frama_val else -1
        except Exception as e:
            logger.warning(f"[BACKTEST] HTF bias fetch failed for {ticker} {tf}: {e}")

        signals_found = 0
        history = {} if dry_run else load_signals_history()

        # Effective filter flags for this run: the live toggles, then any
        # per-run overrides (local dict - _cfg is never mutated).
        _flt = current_filter_flags(ticker, tf)
        for _k, _v in (filter_overrides or {}).items():
            if _k in _flt:
                _flt[_k] = bool(_v)
        _stats = {"funnel": {}, "trades": []} if (collect_stats and dry_run) else None
        _trig_tbl = bool(trigger_table and _stats is not None)
        # Low-volume gate ratio of every bar (trigger table only - nothing else
        # needs it, and the rolling median costs a little on long histories).
        _vm_arr = None
        if _trig_tbl:
            _vm_tf_ms = volume_gate.infer_tf_ms(df)
            _vm_arr = {
                _m: volume_gate.metric_series(
                    df, _vm_tf_ms,
                    _cfg.VOLUME_GATE["baseline_days"] if volume_baseline_days is None else volume_baseline_days,
                    _m,
                ).to_numpy()
                for _m in volume_gate.METRICS
            }
        _all_on = {k: True for k in FILTER_KEYS}

        # Hurst is always computed above (unlike check_signals, not gated
        # behind ENABLE_HURST_FILTER) and is NaN for its first HURST_WINDOW
        # bars while warming up. Starting the loop at a flat idx=50 used to
        # walk straight into that warm-up window whenever the filter was on,
        # so every signal in idx 50..HURST_WINDOW-1 was unconditionally
        # blocked (hurst_ok = False on NaN) and never entered the training
        # history — silently skewing the adaptive TP/SL calibration toward
        # later, possibly less volatile data. Start past warm-up so those
        # bars are eligible on equal footing with the rest of the backtest.
        #
        # 🆕 FIX (external review, P1): only reserve those extra bars when
        # the filter is actually on. It was unconditional before — with
        # ENABLE_HURST_FILTER off (the default), that discarded ~110 bars
        # of otherwise-usable training data for a filter that isn't even
        # active, shrinking the calibration sample for no reason.
        start_idx = max(50, _cfg.HURST_WINDOW.get(tf, 100) + 10) if _flt["hurst"] else 50

        # 🆕 FIX (external review, P0): the loop below used to have no
        # concept of a track already being "in a position" — every idx
        # where a signal condition was true immediately got its own
        # independent future_idx simulation, with no cooldown either. Since
        # live only ever allows ONE open position per track (a_in_long/
        # a_in_short etc. block re-entry until close_trade() runs, then
        # cooldown_ok() gates the next attempt), the backtest could and did
        # record multiple overlapping "trades" for the same track — e.g. a
        # signal at bar 100 simulated through bar 150, while a second signal
        # at bar 110 (still technically "inside" the first one, if this were
        # live) got its own separate, overlapping simulation. That directly
        # corrupts the MFE/MAE/win-rate distributions used to calibrate
        # adaptive TP/SL, since the training data represents a trading
        # pattern (parallel overlapping entries per track) the live bot
        # never actually executes.
        #
        # next_available_idx[track] mirrors live's in_position + cooldown
        # combined into one bar index: a track's signal conditions are only
        # even evaluated once idx reaches that value, and it's pushed
        # forward to (exit_idx + COOLDOWN_BARS) every time a simulated trade
        # for that track closes — one position at a time, with the same
        # cooldown gap live enforces, matching the real trading model.
        next_available_idx = {t: -1 for t in _cfg.TRACKS}

        # 🆕 FIX (external review, P1): was a flat `len(df) - 100`, decoupled
        # from _cfg.MAX_HOLD_BARS (default 20) — see the future_idx loop
        # below for why that matters. Reserve exactly enough trailing bars
        # for the longest simulation the hold period actually needs, not a
        # number that happened to match an old hardcoded default.
        _tail_reserve = _cfg.MAX_HOLD_BARS
        for idx in range(start_idx, len(df) - _tail_reserve):
            close_v = float(df["close"].iloc[idx])
            open_v = float(df["open"].iloc[idx])
            atr_v = max(float(atr14.iloc[idx]), 1e-8)
            atr_pct_v = float(atr_pct.iloc[idx])
            chop_v = float(chop.iloc[idx])

            atr_ok = ATR_MIN <= atr_pct_v <= ATR_MAX
            chop_ok = chop_v < CHOP_THRESHOLD.get(tf, 61.8)

            frama_slope = float(fs.iloc[idx]) - float(fs.iloc[idx - 1])
            slope_long = frama_slope > 0
            slope_short = frama_slope < 0

            frama_dir_v = int(fdir.iloc[idx])
            frama_bull = frama_dir_v == 1
            frama_bear = frama_dir_v == -1

            hh10_prev = float(df["high"].iloc[max(0, idx-10):idx].max())
            ll10_prev = float(df["low"].iloc[max(0, idx-10):idx].min())
            fake_break_long = float(df["high"].iloc[idx]) > hh10_prev and close_v < hh10_prev
            fake_break_short = float(df["low"].iloc[idx]) < ll10_prev and close_v > ll10_prev

            ll5_prev = float(df["low"].iloc[max(0, idx-5):idx].min())
            hh5_prev = float(df["high"].iloc[max(0, idx-5):idx].max())
            liq_sweep_long = float(df["low"].iloc[idx]) < ll5_prev and close_v > ll5_prev and close_v > open_v
            liq_sweep_short = float(df["high"].iloc[idx]) > hh5_prev and close_v < hh5_prev and close_v < open_v

            hurst_v = float(hurst.iloc[idx])
            hurst_ok = _hurst_passes(hurst_v, _cfg.HURST_MODE, _cfg.HURST_MIN_DEVIATION)

            bt_regime = "CHAOS" if atr_pct_v > ATR_MAX else "TREND" if atr_pct_v > ATR_MIN * 1.5 else "NORMAL"
            warmed_up_bt = mfi_valid_cumcount.iloc[idx] >= _cfg.MFI_TRAINING

            # One shared pass/fail definition (filter_checks) for the decision
            # AND the funnel stats, so they can't disagree. HTF used to be
            # applied separately on the sig_* lines below; it is simply one
            # more AND here (same result: HTF bias 0 fails both sides).
            htf_bias_v = htf_bias_arr[idx]
            _fails_long = failing_filters(
                filter_checks(True, frama_dir_v, frama_slope, chop_ok, atr_ok, htf_bias_v,
                              fake_break_long, liq_sweep_short, hurst_ok), _flt)
            _fails_short = failing_filters(
                filter_checks(False, frama_dir_v, frama_slope, chop_ok, atr_ok, htf_bias_v,
                              fake_break_short, liq_sweep_long, hurst_ok), _flt)
            filter_long = not _fails_long
            filter_short = not _fails_short


            mfi_bull_sig = crossover(mfi, level_os, idx)
            mfi_bear_sig = crossunder(mfi, level_ob, idx)
            and_bull_sig = crossover2(and_osc, and_sig, idx)
            and_bear_sig = crossunder2(and_osc, and_sig, idx)

            bs_and_bull = bars_since_crossover2(and_osc, and_sig, idx, _cfg.LOOKBACK)
            bs_mfi_bull = bars_since_crossover(mfi, level_os, idx, _cfg.LOOKBACK)
            bs_and_bear = bars_since_crossunder2(and_osc, and_sig, idx, _cfg.LOOKBACK)
            bs_mfi_bear = bars_since_crossunder(mfi, level_ob, idx, _cfg.LOOKBACK)

            confirm_long_a = (mfi_bull_sig and bs_and_bull <= _cfg.LOOKBACK) or (and_bull_sig and bs_mfi_bull <= _cfg.LOOKBACK)
            confirm_short_a = (mfi_bear_sig and bs_and_bear <= _cfg.LOOKBACK) or (and_bear_sig and bs_mfi_bear <= _cfg.LOOKBACK)

            htf_bull_bt = htf_bias_arr[idx] == 1
            htf_bear_bt = htf_bias_arr[idx] == -1

            # (the MTF-bias gate now lives inside filter_long/filter_short, for
            # BOTH tracks - same as live, where it sits in filter_long/short)
            sig_a_long  = confirm_long_a  and filter_long  and warmed_up_bt
            sig_a_short = confirm_short_a and filter_short and warmed_up_bt
            sig_u_long  = bool(ut_buy.iloc[idx])  and filter_long
            sig_u_short = bool(ut_sell.iloc[idx]) and filter_short

            # Raw triggers (before any filter) - only used for the funnel stats.
            _raw_trig = {
                ("a", "long"): bool(confirm_long_a and warmed_up_bt),
                ("a", "short"): bool(confirm_short_a and warmed_up_bt),
                ("u", "long"): bool(ut_buy.iloc[idx]),
                ("u", "short"): bool(ut_sell.iloc[idx]),
            }

            # 🆕 (external review, component-backtest): market_structure/
            # relative_strength for THIS bar, computed at most once (lazily,
            # only if at least one track's signal actually fires here) and
            # reused across all triggered tracks/sides below — they're not
            # side- or track-dependent, only their contribution to each
            # side's confidence score is (see _rs_vp_components()). Sliced
            # to df.iloc[:idx+2] so get_market_structure()'s own internal
            # iloc[-2]/iloc[-1] convention (last CONFIRMED bar / still-
            # forming bar) lines up with idx being the confirmed signal bar
            # — exactly mirroring how live's df[..., :-2] vs [-1] split
            # works, just replayed at a historical idx instead of "now".
            ms_this_bar = None
            rs_this_bar = None
            if compute_confidence and (sig_a_long or sig_a_short or sig_u_long or sig_u_short):
                try:
                    ms_slice = df.iloc[:min(idx + 2, len(df))]
                    if len(ms_slice) >= 10:
                        ms_this_bar = get_market_structure(ms_slice, ticker, tf)
                except Exception as e:
                    logger.warning(f"[BACKTEST] {ticker} {tf} idx={idx}: market_structure failed: {e}")

                if rs_merged is not None:
                    pos = rs_ts_to_pos.get(int(df["timestamp"].iloc[idx]))
                    if pos is not None:
                        try:
                            rs_this_bar = calc_relative_strength(
                                rs_merged["asset_close"].iloc[:pos + 1],
                                rs_merged["benchmark_close"].iloc[:pos + 1],
                            )
                        except Exception as e:
                            logger.warning(f"[BACKTEST] {ticker} {tf} idx={idx}: relative_strength failed: {e}")

            for track, side, sig_ok in [
                ("a", "long", sig_a_long), ("a", "short", sig_a_short),
                ("u", "long", sig_u_long), ("u", "short", sig_u_short),
            ]:
                if track not in tracks:
                    continue
                if idx < next_available_idx[track] and not _trig_tbl:
                    continue

                if _trig_tbl:
                    # every raw trigger gets simulated; filters are applied later
                    # by replay_filter_set()
                    if not _raw_trig[(track, side)]:
                        continue
                    sig_ok = True
                    _tbl_checks = filter_checks(
                        side == "long", frama_dir_v, frama_slope, chop_ok, atr_ok, htf_bias_v,
                        fake_break_long if side == "long" else fake_break_short,
                        liq_sweep_short if side == "long" else liq_sweep_long, hurst_ok)
                    _tbl_fails = failing_filters(_tbl_checks, _all_on)
                elif _stats is not None and _raw_trig[(track, side)]:
                    _fl = _stats["funnel"].setdefault(f"{track}_{side}", {
                        "triggers": 0, "passed": 0,
                        "blocked_by": {k: 0 for k in FILTER_KEYS}, "sole": {k: 0 for k in FILTER_KEYS},
                    })
                    _fl["triggers"] += 1
                    _f = _fails_long if side == "long" else _fails_short
                    if not _f:
                        _fl["passed"] += 1
                    for _name in _f:
                        _fl["blocked_by"][_name] += 1
                    if len(_f) == 1:
                        _fl["sole"][_f[0]] += 1

                if not sig_ok:
                    continue

                # 🆕 FIX (external review, P0): as_of prevents adaptive
                # TP/SL for this historical bar from seeing records that,
                # chronologically, didn't exist yet at this point — either
                # later records from THIS SAME backtest run (idx increases
                # monotonically, but signals_history.json accumulates as we
                # go) or real live trades saved before this backtest/backfill
                # happened to run. Without this, a backtest signal from
                # e.g. 2025 could get calibrated partly from 2026 live
                # trades — pure look-ahead bias.
                as_of_ts = normalize_timestamp(int(df["timestamp"].iloc[idx]))

                sl, sl_desc = calculate_adaptive_sl(close_v, side, ticker, tf, fs, fu, fl, atr14, idx, as_of=as_of_ts, track=track)
                risk_fixed = abs(close_v - sl)
                tp1, tp2, tp_desc = calculate_combined_tp(ticker, tf, side, close_v, sl, df, idx, atr14, bt_regime, as_of=as_of_ts, track=track)
                # 🆕 FIX: the backtest used to check tp_hit against tp1
                # (statistical, no RR cap), while live trading actually
                # exits at tp2 (same calculate_combined_tp, but with the RR
                # cap — see open_position(), tp = tp2). Because of this, the
                # stats (win-rate/MFE/MAE) that calibrate
                # calculate_combined_tp for FUTURE signals were trained on a
                # different exit criterion than live trading actually uses.
                # Now both paths match.
                tp = tp2

                entry_p = close_v
                base_idx = idx
                max_favorable = max_adverse = 0.0
                _ensure_history_slot(history, ticker, tf)

                tp_hit = sl_hit = False
                exit_price = entry_p
                bars_held = 0
                loop_range = range(base_idx + 1, min(base_idx + _cfg.MAX_HOLD_BARS + 1, len(df)))

                # 🆕 FIX (external review, P0): backtest used to check only
                # the ORIGINAL sl/tp2 on every future bar, with no concept
                # of TP1 at all — live's real mechanics are two-stage (TP1
                # hit -> 50% closed -> SL moves to breakeven/half_tp1 ->
                # remainder rides to TP2 or the moved SL). A backtest trade
                # that would have banked TP1 and then given back the
                # remainder at breakeven was recorded as a plain full "sl"
                # loss — same label and PnL as a trade that never worked at
                # all — systematically pessimistic training data for
                # adaptive TP/SL, hit-rate, and regime stats. tp1_reached
                # tracks whether TP1 was crossed at any point (for PnL/label
                # purposes) even on the branch where price ran straight
                # through TP1 and TP2 in the same continuous move.
                current_sl = sl
                tp1_reached = False

                # 🆕 SL checked before TP on each bar below — see
                # config.SAME_BAR_EXIT_POLICY and check_tp_sl_hit()'s
                # docstring for why (a single bar's high/low can't tell you
                # which was actually touched first if both fall within its
                # range; this keeps backtest and live agreeing on the same
                # conservative resolution).
                # 🆕 FIX (external review, P1): was hardcoded to a flat 100
                # bars, independent of _cfg.MAX_HOLD_BARS (live force-closes
                # at 20 by default) — the backtest was simulating "cancelled"
                # outcomes on a 5x-longer holding period than live actually
                # allows, so its MFE/MAE/win-rate stats for cancelled trades
                # (and how often a trade even reaches "cancelled" vs. TP/SL
                # within the real hold window) didn't represent what live
                # trading actually does.
                for future_idx in loop_range:
                    fh = float(df["high"].iloc[future_idx])
                    fl_ = float(df["low"].iloc[future_idx])
                    fc = float(df["close"].iloc[future_idx])
                    bars_held = future_idx - base_idx

                    if side == "long":
                        favorable = (fh - close_v) / close_v * 100
                        adverse = (close_v - fl_) / close_v * 100
                        max_favorable = max(max_favorable, favorable)
                        max_adverse = max(max_adverse, adverse)

                        if not tp1_reached:
                            # 🆕 FIX (2026-09, real trade + Kimi audit): a
                            # bar that crosses BOTH TP1 and the (pre-TP1) SL
                            # is the same unprovable-intrabar-order ambiguity
                            # as SAME_BAR_EXIT_POLICY handles for SL vs TP2 —
                            # see config.SAME_BAR_TP1_POLICY and
                            # check_tp_sl_hit()'s docstring (signals.py) for
                            # the live-path mirror of this exact block. TP2
                            # excluded (fh < tp) because reaching TP2 in the
                            # same bar is already an unambiguous full win,
                            # handled below regardless of this policy. Under
                            # "tp1_first" the new (tighter) stop necessarily
                            # falls within THIS bar's range whenever the old
                            # one did (breakeven/half_tp1 only ever tighten
                            # toward entry), so the position closes on this
                            # same bar at the moved stop rather than deferring
                            # to a later one.
                            if _cfg.SAME_BAR_TP1_POLICY == "tp1_first" and fh >= tp1 and fh < tp and fl_ <= current_sl:
                                tp1_reached = True
                                current_sl = _tp1_moved_sl(entry_p, tp1, side, fraction=tp1_sl_fraction)
                                sl_hit = True
                                exit_price = current_sl
                                break
                            if fl_ <= current_sl:
                                sl_hit = True
                                exit_price = current_sl
                                break
                            if fh >= tp:
                                # Reached TP2 directly — since tp1 < tp2 on
                                # the same side, this necessarily passed
                                # through TP1 in the same continuous move
                                # (unlike SL vs TP, these aren't ambiguous
                                # relative to each other). Live's own
                                # continuous ticker check would register
                                # both essentially at once — same result
                                # here: a full win, both legs positive.
                                tp1_reached = True
                                tp_hit = True
                                exit_price = tp
                                break
                            if fh >= tp1:
                                # 🆕 Mirrors live's sl_moved_after_bar: don't
                                # also check the moved SL / TP2 on THIS same
                                # bar — only from the next one onward, since
                                # we can't know whether the touch happened
                                # at the start or end of this bar's range.
                                tp1_reached = True
                                current_sl = _tp1_moved_sl(entry_p, tp1, side, fraction=tp1_sl_fraction)
                                continue
                        else:
                            if fl_ <= current_sl:
                                sl_hit = True
                                exit_price = current_sl
                                break
                            if fh >= tp:
                                tp_hit = True
                                exit_price = tp
                                break
                    else:
                        favorable = (close_v - fl_) / close_v * 100
                        adverse = (fh - close_v) / close_v * 100
                        max_favorable = max(max_favorable, favorable)
                        max_adverse = max(max_adverse, adverse)

                        if not tp1_reached:
                            # 🆕 FIX (2026-09, real trade + Kimi audit): see
                            # the identical comment in the long branch above
                            # and check_tp_sl_hit()'s docstring — same
                            # SAME_BAR_TP1_POLICY resolution, mirrored for
                            # shorts (fh <= sl becomes fh >= sl, fl_ <= tp1
                            # stays the same direction as the long case's
                            # fh >= tp1 since shorts profit downward).
                            if _cfg.SAME_BAR_TP1_POLICY == "tp1_first" and fl_ <= tp1 and fl_ > tp and fh >= current_sl:
                                tp1_reached = True
                                current_sl = _tp1_moved_sl(entry_p, tp1, side, fraction=tp1_sl_fraction)
                                sl_hit = True
                                exit_price = current_sl
                                break
                            if fh >= current_sl:
                                sl_hit = True
                                exit_price = current_sl
                                break
                            if fl_ <= tp:
                                tp1_reached = True
                                tp_hit = True
                                exit_price = tp
                                break
                            if fl_ <= tp1:
                                tp1_reached = True
                                current_sl = _tp1_moved_sl(entry_p, tp1, side, fraction=tp1_sl_fraction)
                                continue
                        else:
                            if fh >= current_sl:
                                sl_hit = True
                                exit_price = current_sl
                                break
                            if fl_ <= tp:
                                tp_hit = True
                                exit_price = tp
                                break

                if not tp_hit and not sl_hit and bars_held > 0:
                    exit_price = float(df["close"].iloc[min(base_idx + bars_held, len(df) - 1)])

                # 🆕 See the next_available_idx comment above the outer loop —
                # this is where the "position" for this track actually
                # closes in the simulation; block re-entry for this track
                # until COOLDOWN_BARS past that point, same as live.
                exit_idx = base_idx + bars_held
                if not _trig_tbl:
                    # a full stop-out ("sl", not sl_after_tp1) may carry a longer
                    # cooldown - same rule close_trade() applies live
                    next_available_idx[track] = exit_idx + _cfg.cooldown_bars_after(
                        "sl" if (sl_hit and not tp1_reached) else "other")

                _ensure_history_slot(history, ticker, tf)
                # 🆕 FIX BUG-LO008 (backtest side of it): a trade where TP1
                # already banked profit and the remainder gave it back at
                # the moved SL gets its own "sl_after_tp1" label — same
                # convention close_trade() already uses live — instead of
                # being indistinguishable from a full loss at the original
                # SL. tp_hit==True already implies a full win regardless of
                # whether TP1 was crossed on the way (see the "reached TP2
                # directly" branch above), so only the sl_hit branch needs
                # to check tp1_reached.
                exit_type = "tp" if tp_hit else ("sl_after_tp1" if (sl_hit and tp1_reached) else "sl" if sl_hit else "cancelled")

                # 🆕 Real two-leg economics once TP1 was crossed — same
                # formula as state.update_signal_record()/signals.close_trade()
                # for the live path: half the position's outcome is locked
                # in at TP1, the other half at wherever it actually closed
                # (moved SL, TP2, or a force-close price if never resolved).
                if tp1_reached:
                    tp1_leg_pct = (tp1 - entry_p) / entry_p * 100 if side == "long" else (entry_p - tp1) / entry_p * 100
                    remainder_leg_pct = (exit_price - entry_p) / entry_p * 100 if side == "long" else (entry_p - exit_price) / entry_p * 100
                    moved_pct = (tp1_leg_pct + remainder_leg_pct) / 2
                else:
                    moved_pct = (exit_price - entry_p) / entry_p * 100 if side == "long" else (entry_p - exit_price) / entry_p * 100

                # 🆕 (external review, component-backtest): same shape
                # calc_confidence() builds live, from the local vars this
                # loop already computes for entry filtering — onchain_bias
                # omitted (see compute_confidence's docstring for why),
                # relative_strength/volume_profile from _rs_vp_components()
                # so they score identically to how live would score the
                # same market_structure/rel_strength reading.
                confidence_components_bt = None
                if compute_confidence:
                    is_long = side == "long"
                    a_sig = sig_a_long if is_long else sig_a_short
                    u_sig = sig_u_long if is_long else sig_u_short
                    confidence_components_bt = {
                        "regime_chop": 20 if chop_ok else 0,
                        "regime_atr": 20 if atr_ok else 0,
                        "frama": 15 if (frama_bull if is_long else frama_bear) else 0,
                        "signal_confluence": 25 if (a_sig and u_sig) else 10 if (a_sig or u_sig) else 0,
                        "htf_bias": 20 if (htf_bull_bt if is_long else htf_bear_bt) else 0,
                    }
                    confidence_components_bt.update(_rs_vp_components(is_long, rs_this_bar, ms_this_bar))

                # 🆕 raw_mfe_pct / raw_mae_pct: what price did over the WHOLE
                # MAX_HOLD_BARS window after entry, not just up to the TP/SL
                # that closed the trade. A live record gets these from
                # update_raw_outcome(), which keeps watching price after the
                # exit; a backtest already holds those bars, so it takes the
                # window's extremes directly (state.raw_extremes_over_bars —
                # same formulas, same horizon: loop_range above). Without this
                # the Components analysis could only trust live records for
                # avg_raw_mfe. Never below max_favorable/adverse_pct, which
                # cover the same bars up to the exit.
                _raw = raw_extremes_over_bars(
                    side, close_v,
                    df["high"].iloc[loop_range.start:loop_range.stop].tolist(),
                    df["low"].iloc[loop_range.start:loop_range.stop].tolist(),
                )

                rec_bt = {
                    "entry": round_price(close_v),
                    "exit": round_price(exit_price),
                    "exit_type": exit_type,
                    "bars_held": bars_held,
                    "moved_pct": round(moved_pct, 4),
                    "timestamp": normalize_timestamp(int(df["timestamp"].iloc[idx])),
                    "max_favorable_pct": round(max_favorable, 4),
                    "max_adverse_pct": round(max_adverse, 4),
                    **({"raw_mfe_pct": max(_raw[0], round(max_favorable, 4)),
                        "raw_mae_pct": max(_raw[1], round(max_adverse, 4))} if _raw else {}),
                    "regime": bt_regime,
                    "track": track,
                    "confidence_components": confidence_components_bt,
                    # 🆕 FIX (external review, TP1-mode comparison): exit_type
                    # alone can't tell "cancelled after touching TP1" apart
                    # from "cancelled without ever reaching TP1" — and since
                    # the MAX_HOLD_BARS horizon is measured from ENTRY, not
                    # from the TP1-hit bar, a LOOSER post-TP1 SL (e.g.
                    # breakeven) needs a bigger adverse move to resolve and
                    # is systematically more likely to run out of bars
                    # before resolving than a TIGHTER one (e.g.
                    # three_quarter_tp1) — so different tp1_sl_fraction runs
                    # over the IDENTICAL historical window can end up with
                    # different numbers of "cancelled" trades, silently
                    # dropping more samples for looser fractions. Persisting
                    # tp1_reached lets a consumer (tp1sim_cmd) recover those
                    # trades instead of having that asymmetric dropout
                    # quietly bias a cross-fraction comparison.
                    "tp1_reached": bool(tp1_reached),
                    # origin tag (history_tools.classify_record_source); a real
                    # bootstrap run writes plain "backtest"
                    "source": "backtest",
                }
                history[ticker][tf][side].append(rec_bt)
                history[ticker][tf][side] = history[ticker][tf][side][-_cfg.history_keep():]
                if _stats is not None:
                    _stats["trades"].append({
                        "track": track, "side": side, "exit_type": exit_type,
                        "moved_pct": round(moved_pct, 4), "regime": bt_regime,
                        "tp1_reached": bool(tp1_reached), "bars_held": bars_held,
                        **({"idx": idx, "exit_idx": exit_idx, "fails": _tbl_fails,
                            # what price did on the way (% of entry) and how far the ORIGINAL
                            # SL / TP1 / TP2 were - the exit side of the autopsy
                            "mfe": rec_bt["max_favorable_pct"], "mae": rec_bt["max_adverse_pct"],
                            "raw_mfe": rec_bt.get("raw_mfe_pct"), "raw_mae": rec_bt.get("raw_mae_pct"),
                            "sl_pct": round(abs(entry_p - sl) / entry_p * 100, 4),
                            "tp1_pct": round(abs(tp1 - entry_p) / entry_p * 100, 4),
                            "tp2_pct": round(abs(tp2 - entry_p) / entry_p * 100, 4),
                            "vol_ratio": volume_gate.ratio_or_none(_vm_arr["bar"][idx]),
                            "vm": {_m: volume_gate.ratio_or_none(_a[idx]) for _m, _a in _vm_arr.items()},
                            "ts": int(df["timestamp"].iloc[idx])} if _trig_tbl else {}),
                        **({"ts": int(df["timestamp"].iloc[idx]), "rec": rec_bt}
                           if (collect_records and not _trig_tbl) else {}),
                    })
                signals_found += 1

        if dry_run:
            logger.info(f"[BACKTEST] {ticker} {tf}: (dry run, tp1_sl_fraction={tp1_sl_fraction}) found {signals_found} historical signals")
            if _stats is not None:
                if collect_records and not _trig_tbl:
                    # What the loop above really evaluated: signals can only exist from
                    # start_idx on (A-track from its MFI warm-up on) and up to the last
                    # bar that still has MAX_HOLD_BARS of future behind it.
                    _ts_all = df["timestamp"].to_numpy()
                    _a_first = int(np.argmax(mfi_valid_cumcount.to_numpy() >= _cfg.MFI_TRAINING)) \
                        if bool((mfi_valid_cumcount.to_numpy() >= _cfg.MFI_TRAINING).any()) else len(df)
                    _last = max(start_idx, len(df) - _tail_reserve - 1)
                    _stats["coverage"] = {
                        "bars": int(len(df)),
                        "first_ts": int(_ts_all[0]),
                        "last_ts": int(_ts_all[-1]),
                        "eval_from_ts": int(_ts_all[min(start_idx, len(df) - 1)]),
                        "a_eval_from_ts": int(_ts_all[min(max(start_idx, _a_first), len(df) - 1)]),
                        "eval_to_ts": int(_ts_all[min(_last, len(df) - 1)]),
                    }
                if _trig_tbl and collect_series:
                    def _arr(s, dt=np.float64):
                        return np.asarray(s, dtype=dt)
                    _stats["series"] = {
                        "ts": _arr(df["timestamp"], np.int64),
                        "open": _arr(df["open"]), "high": _arr(df["high"]),
                        "low": _arr(df["low"]), "close": _arr(df["close"]),
                        "volume": _arr(df["volume"]),
                        "frama": _arr(fs), "frama_dir": _arr(fdir),
                        "mfi": _arr(mfi), "mfi_os": _arr(level_os), "mfi_ob": _arr(level_ob),
                        "and_osc": _arr(and_osc), "and_sig": _arr(and_sig),
                        "ut_buy": _arr(ut_buy, bool), "ut_sell": _arr(ut_sell, bool),
                        "hurst": _arr(hurst), "chop": _arr(chop),
                        "atr": _arr(atr14), "atr_pct": _arr(atr_pct),
                        "htf_bias": _arr(htf_bias_arr),
                    }
                history["__stats__"] = _stats
            return signals_found, history, bars_fetched

        save_signals_history(history)
        logger.info(f"[BACKTEST] {ticker} {tf}: found {signals_found} historical signals")
        return signals_found

    except Exception as e:
        logger.error(f"[BACKTEST] Failed for {ticker} {tf}: {e}", exc_info=True)
        return (0, {}, bars_fetched) if dry_run else 0


def _prefetch_backtest_inputs(exchange: ccxt.Exchange, ticker: str, tf: str, num_bars: int,
                              need_benchmark: bool) -> Dict:
    """Blocking - run it in a thread. The network half of a dry-run backtest:
    everything backtest_history() would fetch through `exchange` (main OHLCV,
    the relative-strength benchmark, the HTF series), done once up front so
    the CPU half can run in a worker process that has no exchange at all.

    Mirrors the fetches inside backtest_history() exactly (same helpers, same
    sizes), so a backtest fed these frames behaves like one that fetched
    them itself. Returns {"bars_fetched", "df", "benchmark_df", "htf_df"};
    df is None when there aren't enough bars to simulate on.
    """
    out: Dict = {"bars_fetched": 0, "df": None, "benchmark_df": None, "htf_df": None}
    bars = _fetch_ohlcv_paginated(exchange, ticker, tf, num_bars)
    out["bars_fetched"] = len(bars or [])
    if not bars or len(bars) < 100:
        logger.warning(f"[BACKTEST] Not enough bars for {ticker} {tf}")
        return out
    if len(bars) < num_bars:
        logger.warning(
            f"[BACKTEST] {ticker} {tf}: requested {num_bars} bars, got {len(bars)} "
            f"(that may be all the history the exchange has for this pair/timeframe)"
        )
    out["df"] = parse_ohlcv(bars)

    if need_benchmark:
        benchmark_ticker = default_benchmark_for(ticker)
        if benchmark_ticker is not None:
            try:
                benchmark_bars = _fetch_ohlcv_paginated(exchange, benchmark_ticker, tf, len(bars))
                if benchmark_bars and len(benchmark_bars) >= 30:
                    out["benchmark_df"] = parse_ohlcv(benchmark_bars)
            except Exception as e:
                logger.warning(f"[BACKTEST] {ticker} {tf}: relative-strength benchmark fetch failed: {e}")

    try:
        htf_bars = _fetch_htf_bars(exchange, ticker, tf, _cfg.htf_for(tf), num_bars)
        if htf_bars and len(htf_bars) >= 100:
            out["htf_df"] = parse_ohlcv(htf_bars)
    except Exception as e:
        logger.warning(f"[BACKTEST] HTF bias fetch failed for {ticker} {tf}: {e}")
    return out


def _report_progress(progress: Optional[Callable[[int, int, str], None]], done: int, total: int, message: str) -> None:
    """Progress callbacks must never be able to break a simulation."""
    if progress is None:
        return
    try:
        progress(done, total, message)
    except Exception as e:
        logger.debug(f"progress callback failed: {e}")


async def run_tp1_mode_comparison(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 3000,
                                  progress: Optional[Callable[[int, int, str], None]] = None,
                                  workers: Optional[int] = None) -> Dict:
    """Compares breakeven/quarter/half/three_quarter SL-after-TP1 modes on
    real historical OHLCV via dry-run backtest_history() calls — one per
    (ticker, tf, fraction) combo, sharing one fetched df across all 4
    fractions per ticker/tf. Never writes to signals_history.json or
    touches the live TP1_SL_MODE setting.

    🆕 (external review, TP1-mode comparison): shared between
    discord_commands.py's !tp1sim and web_api.py's /api/tp1sim so both
    surfaces run and report the identical comparison — single source of
    truth for what used to only live inline in the Discord command.

    Returns:
        {
            "bar_coverage": [{"ticker":.., "tf":.., "requested":.., "got":..}, ...],
            "modes": {
                "breakeven": [{"track":.., "regime":.., "n":.., "n_timeout":..,
                                "win_rate":.., "avg_pnl":..}, ...],
                "quarter_tp1": [...], "half_tp1": [...], "three_quarter_tp1": [...],
            },
        }

    n_timeout counts records that reached TP1 but neither TP2 nor the
    moved SL resolved within MAX_HOLD_BARS of entry (see
    backtest_history()'s tp1_reached field) — included in avg_pnl (their
    force-close PnL is real) but not counted as a win, since their actual
    outcome past that point is unknown. See tp1sim_cmd's docstring for the
    fuller reasoning (asymmetric dropout across fractions).
    """
    # 🆕 CPU-bound work runs on a process pool (sim_pool.py: SIM_WORKERS, default
    # = all usable cores, 1 = the old single-thread behaviour). The exchange
    # is only used here, in the parent, to fetch each ticker/tf ONCE (plus the
    # HTF series); every fraction then simulates on those shared frames.
    # progress(done, total, message) is called as backtests finish.
    buckets: Dict[tuple, list] = {}
    bar_coverage: List[Dict] = []
    fractions = list(_cfg.TP1_SL_MODE_FRACTIONS.items())
    counters = {"done": 0, "total": len(tickers) * len(tfs) * len(fractions)}
    submitted: List[tuple] = []  # (ticker, tf, mode_name, future)

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
                try:
                    inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                except Exception as e:
                    logger.error(f"run_tp1_mode_comparison: fetch error for {t} {f}: {e}")
                    counters["total"] -= len(fractions)
                    continue
                if inputs["df"] is None:
                    bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                    counters["total"] -= len(fractions)
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": len(inputs["df"])})

                for mode_name, fraction in fractions:
                    fut = pool.submit({
                        "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                        "tp1_sl_fraction": fraction, "dry_run": True, "df": inputs["df"],
                        "compute_confidence": False, "benchmark_df": None, "htf_df": inputs["htf_df"],
                    })
                    fut.add_done_callback(_on_done(f"{t} {f} {mode_name}"))
                    submitted.append((t, f, mode_name, fut))

        outcomes = await asyncio.gather(*(item[3] for item in submitted), return_exceptions=True)

    for (t, f, mode_name, _), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_tp1_mode_comparison: backtest error for {t} {f} {mode_name}: {outcome!r}")
            continue
        count, history, bars_fetched = outcome
        for side in ("long", "short"):
            for rec in history.get(t, {}).get(f, {}).get(side, []):
                et = rec.get("exit_type")
                if et in ("tp", "sl_after_tp1") or (et == "cancelled" and rec.get("tp1_reached")):
                    key = (mode_name, rec.get("track", "?"), rec.get("regime", "?"))
                    buckets.setdefault(key, []).append(rec)

    modes_out: Dict[str, List[Dict]] = {m: [] for m in _cfg.TP1_SL_MODE_FRACTIONS}
    for mode_name in _cfg.TP1_SL_MODE_FRACTIONS:
        rows = sorted((k, v) for k, v in buckets.items() if k[0] == mode_name)
        for (_, track, regime), recs in rows:
            n = len(recs)
            n_timeout = sum(1 for r in recs if r.get("exit_type") == "cancelled")
            wins = sum(1 for r in recs if r.get("exit_type") == "tp")
            avg_pnl = sum(r.get("moved_pct", 0.0) for r in recs) / n
            modes_out[mode_name].append({
                "track": track,
                "regime": regime,
                "n": n,
                "n_timeout": n_timeout,
                "win_rate": round(wins / n, 4) if n else 0.0,
                "avg_pnl": round(avg_pnl, 4),
            })

    return {"bar_coverage": bar_coverage, "modes": modes_out}


async def run_component_backtest(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 3000, min_samples: int = 30, group_by: Optional[List[str]] = None,
                                 progress: Optional[Callable[[int, int, str], None]] = None,
                                 workers: Optional[int] = None) -> Dict:
    """Replays real historical OHLCV through dry-run backtest_history(...,
    compute_confidence=True) across the given tickers/tfs, merges the
    resulting records, and runs them through
    state.analyze_confidence_components() — the exact same report
    !components builds from live history, just sourced from a backtest
    instead of waiting for the live bot to accumulate signals.

    🆕 (external review, component-backtest): shared between
    discord_commands.py's !compsim and web_api.py's /api/compsim.

    group_by — 🆕 (external review, component-backtest follow-up):
    forwarded to analyze_confidence_components() (see its docstring for
    the exact effect). Defaults to ["track", "regime"] here — unlike live
    !components, a backtest run easily produces enough samples per cell
    for the finer breakdown to be worth it, and pooling across A/U
    tracks (different strategies entirely) or TREND/NORMAL regimes risks
    hiding a real effect or manufacturing an apparent one that's really
    just two that cancel differently when pooled.

    Returns analyze_confidence_components()'s own report dict (see its
    docstring in state.py) plus a "bar_coverage" key with the same shape
    as run_tp1_mode_comparison()'s. Never writes to signals_history.json.
    """
    if group_by is None:
        group_by = ["track", "regime"]

    # 🆕 Same split as run_tp1_mode_comparison(): fetch in the parent (incl.
    # the BTC benchmark and HTF series), simulate on the process pool.
    combined_history: Dict = {}
    bar_coverage: List[Dict] = []
    counters = {"done": 0, "total": len(tickers) * len(tfs)}
    submitted: List[tuple] = []  # (ticker, tf, future)

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f} (+ benchmark)")
                try:
                    inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, True)
                except Exception as e:
                    logger.error(f"run_component_backtest: fetch error for {t} {f}: {e}")
                    counters["total"] -= 1
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                if inputs["df"] is None:
                    counters["total"] -= 1
                    continue

                fut = pool.submit({
                    "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                    "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                    "compute_confidence": True, "benchmark_df": inputs["benchmark_df"], "htf_df": inputs["htf_df"],
                })
                fut.add_done_callback(_on_done(f"{t} {f}"))
                submitted.append((t, f, fut))

        outcomes = await asyncio.gather(*(item[2] for item in submitted), return_exceptions=True)

    for (t, f, _), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_component_backtest: backtest error for {t} {f}: {outcome!r}")
            continue
        count, history, bars_fetched = outcome
        for side in ("long", "short"):
            combined_history.setdefault(t, {}).setdefault(f, {}).setdefault(side, [])
            combined_history[t][f][side].extend(history.get(t, {}).get(f, {}).get(side, []))

    report = analyze_confidence_components(history=combined_history, min_samples=min_samples, group_by=group_by)
    report["bar_coverage"] = bar_coverage
    return report


# =====================================================================
# 🔍  HISTORY RECONCILE (!btaudit / !btfill, web Backup tab)
# =====================================================================
# The last audit's signals, kept so "apply" does not have to run the backtest again.
# Only one (the newest) is kept; it expires after an hour - the market (and the stored
# history) moves on, and applying a stale audit would be a guess.
_RECONCILE_CACHE: Dict[str, Any] = {}
_RECONCILE_TTL_SECONDS = 3600


async def run_history_reconcile(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 6000,
                                tolerance_bars: int = 2,
                                progress: Optional[Callable[[int, int, str], None]] = None,
                                workers: Optional[int] = None) -> Dict:
    """Replays the CURRENT signal logic over real history (dry-run backtests, one per
    pair/timeframe) and compares every simulated signal with what signals_history.json
    holds - see history_tools.reconcile_slot() for exactly what is reported. Never
    writes anything; the signals that could be added are remembered for
    apply_history_reconcile().

    Returns {"slots": [report per pair/tf], "totals": {...}, "bar_coverage": [...],
    "apply_id": str|None, "keep": int, "tolerance_bars": int}."""
    import history_tools
    counters = {"done": 0, "total": len(tickers) * len(tfs)}
    submitted: List[tuple] = []
    bar_coverage: List[Dict] = []

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
                try:
                    inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                except Exception as e:
                    logger.error(f"run_history_reconcile: fetch error for {t} {f}: {e}")
                    counters["total"] -= 1
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                if inputs["df"] is None:
                    counters["total"] -= 1
                    continue
                fut = pool.submit({
                    "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                    "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                    "compute_confidence": False, "benchmark_df": None, "htf_df": inputs["htf_df"],
                    "collect_stats": True, "collect_records": True,
                })
                fut.add_done_callback(_on_done(f"{t} {f}"))
                submitted.append((t, f, fut))
        outcomes = await asyncio.gather(*(item[2] for item in submitted), return_exceptions=True)

    history_now = load_signals_history()
    slots: List[Dict] = []
    for (t, f, _), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_history_reconcile: backtest error for {t} {f}: {outcome!r}")
            continue
        _count, bt_history, _bars = outcome
        stats = bt_history.get("__stats__") or {}
        slots.append(history_tools.reconcile_slot(
            t, f, stats.get("trades", []), history_now, stats.get("coverage"), tolerance_bars))

    totals = {"backtest": 0, "matched": 0, "missed": 0, "older": 0, "live_only": 0,
              "stale_backtest": 0, "outside": 0, "changed": 0}
    for sl in slots:
        for row in sl["rows"]:
            for k in totals:
                totals[k] += row.get(k, 0)

    apply_id = None
    if slots:
        import uuid
        apply_id = uuid.uuid4().hex[:12]
        _RECONCILE_CACHE.clear()
        _RECONCILE_CACHE.update({"id": apply_id, "created": time.time(), "slots": slots})
    return {
        "slots": [history_tools.public_report(sl) for sl in slots],
        "totals": totals,
        "bar_coverage": bar_coverage,
        "apply_id": apply_id,
        "keep": _cfg.history_keep(),
        "tolerance_bars": tolerance_bars,
    }


def apply_history_reconcile(apply_id: str, do_fill: bool, do_backfill: bool, do_prune: bool = False) -> Dict:
    """Adds the signals found by the audit `apply_id` to signals_history.json:
    do_fill = those missing INSIDE the stored window, do_backfill = those older than
    its start; do_prune = REMOVE the stale backtest records (the ones the current logic no
    longer produces; live records are never touched) - done first, so the room it frees
    counts for the additions. Without do_prune it is add-only, and additions are capped by
    config.history_keep(). A safety backup of the history is taken first - if that
    fails nothing is written. Synchronous on purpose: no await between reading the
    history and saving it, so the scanner cannot interleave.

    Raises ValueError for a stale/unknown apply_id."""
    import history_tools
    import history_backup
    if not (do_fill or do_backfill or do_prune):
        raise ValueError("nothing selected: choose fill, backfill and/or prune")
    cache = _RECONCILE_CACHE
    if not cache or cache.get("id") != apply_id:
        raise ValueError("This audit is no longer available - run the audit again")
    if time.time() - cache.get("created", 0) > _RECONCILE_TTL_SECONDS:
        _RECONCILE_CACHE.clear()
        raise ValueError("This audit is older than an hour - run it again")

    pre = history_backup.create_backup(
        "pre-prune" if do_prune else ("pre-fill" if do_fill else "pre-backfill"),
        f"before {'prune' if do_prune else ''}{' + ' if do_prune and (do_fill or do_backfill) else ''}"
        f"{'fill' if do_fill else ''}{' + ' if do_fill and do_backfill else ''}{'backfill' if do_backfill else ''} of audit {apply_id}")
    history = load_signals_history()
    keep = _cfg.history_keep()
    pruned = sum(history_tools.prune_stale(history, sl) for sl in cache["slots"]) if do_prune else 0
    results = [history_tools.merge_missing(history, sl, keep, do_fill, do_backfill) for sl in cache["slots"]]
    added = sum(r["filled"] + r["backfilled"] for r in results)
    if added or pruned:
        save_signals_history(history)
    if do_fill or do_backfill:
        _RECONCILE_CACHE.clear()      # a prune-only apply leaves the audit usable for the additions
    logger.info(f"[RECONCILE] applied audit {apply_id}: {pruned} stale removed, {added} signals added (backup {pre['id']})")
    return {
        "pruned": pruned,
        "added": added,
        "filled": sum(r["filled"] for r in results),
        "backfilled": sum(r["backfilled"] for r in results),
        "no_room": sum(r["no_room"] for r in results),
        "already_there": sum(r["already_there"] for r in results),
        "slots": [r for r in results if r["filled"] or r["backfilled"] or r["no_room"]],
        "backup_id": pre["id"],
        "keep": keep,
    }


async def run_raw_outcome_fill(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 6000,
                               apply: bool = False,
                               progress: Optional[Callable[[int, int, str], None]] = None) -> Dict:
    """Gives the STORED backtest-origin records a raw_mfe_pct / raw_mae_pct, computed
    from the real bars that followed each entry (see history_tools.fill_raw_outcomes
    for exactly which records qualify and why some are skipped).

    New backtest records get these fields when they are created
    (backtest_history()); this is for the ones already in signals_history.json
    (the bootstrap backtest and the audit fill/backfill additions), which were
    stored without them. Only the two raw_* fields are written, and only where
    missing - max_favorable_pct / max_adverse_pct and everything the adaptive
    TP/SL calibration reads stay exactly as they are.

    apply=False -> report only, nothing is written. apply=True -> a "pre-rawfill"
    safety backup is taken first (if that fails nothing is changed), then the
    fields are written. The write is synchronous (no await between reading the
    history and saving it), so the scanner cannot interleave.

    Returns {"slots": [per pair/tf counts], "totals": {...}, "applied": bool,
    "backup_id": str|None, "bar_coverage": [...], "max_hold_bars": int}."""
    import history_tools
    import history_backup

    total = len(tickers) * len(tfs)
    fetched: Dict[tuple, list] = {}
    bar_coverage: List[Dict] = []
    done = 0
    _report_progress(progress, 0, total, "starting")
    for t in tickers:
        for f in tfs:
            _report_progress(progress, done, total, f"fetching {t} {f}")
            try:
                bars = await asyncio.to_thread(_fetch_ohlcv_paginated, exchange, t, f, num_bars)
            except Exception as e:
                logger.error(f"run_raw_outcome_fill: fetch error for {t} {f}: {e}")
                bars = []
            fetched[(t, f)] = bars
            bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": len(bars)})
            done += 1
            _report_progress(progress, done, total, f"fetched {t} {f}")

    max_hold = _cfg.MAX_HOLD_BARS

    def _pass(history: Dict, write: bool) -> List[Dict]:
        return [history_tools.fill_raw_outcomes(history, t, f, bars, max_hold, apply=write)
                for (t, f), bars in fetched.items()]

    # dry pass first: how many records would get the fields (nothing is written)
    slots = _pass(load_signals_history(), False)
    filled = sum(s["filled"] for s in slots)

    backup_id = None
    applied = False
    if apply and filled:
        pre = history_backup.create_backup("pre-rawfill", f"before filling raw_mfe/raw_mae on {filled} backtest record(s)")
        history = load_signals_history()  # re-read: the backup took a moment
        slots = _pass(history, True)
        if sum(s["filled"] for s in slots):
            save_signals_history(history)
            applied = True
        backup_id = pre["id"]
        logger.info(f"[RAWFILL] raw_mfe/raw_mae written to {sum(s['filled'] for s in slots)} backtest record(s) (backup {backup_id})")

    totals = {k: sum(s[k] for s in slots)
              for k in ("candidates", "filled", "already", "no_bars", "incomplete", "mismatch")}
    return {
        "slots": [s for s in slots if s["candidates"] or s["already"]],
        "totals": totals,
        "applied": applied,
        "backup_id": backup_id,
        "bar_coverage": bar_coverage,
        "max_hold_bars": max_hold,
    }


async def run_components_fill(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 6000,
                              apply: bool = False,
                              progress: Optional[Callable[[int, int, str], None]] = None,
                              workers: Optional[int] = None) -> Dict:
    """Gives the STORED backtest-origin records a confidence_components dict, so the
    Components analysis (Insights -> Components -> Backtest only, `!components backtest`)
    has something to group by. The bootstrap backtest and the audit's fill/backfill run
    with compute_confidence=False, so those records were stored without any.

    How: one dry-run backtest per pair/timeframe with compute_confidence=True (the same
    run !compsim does, BTC benchmark included, on the process pool), then every
    stored record without components is matched to the simulated signal at its bar
    (history_tools.fill_components) and takes that signal's components. A record the
    current logic no longer reproduces finds no partner and stays empty.

    The components are what the CURRENT logic and settings score that bar with - not
    what an older version would have. onchain_bias is omitted (as in !compsim).
    Only "confidence_components" is written, only where missing; nothing else in any
    record changes, live records are never touched, adaptive TP/SL reads none of it.

    apply=False -> report only. apply=True -> a "pre-compfill" safety backup first (if
    that fails nothing is changed), then a synchronous write (no await between reading
    the history and saving it).

    Returns {"slots": [...], "totals": {...}, "applied": bool, "backup_id": str|None,
    "bar_coverage": [...]}."""
    import history_tools
    import history_backup

    counters = {"done": 0, "total": len(tickers) * len(tfs)}
    submitted: List[tuple] = []
    bar_coverage: List[Dict] = []

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f} (+ benchmark)")
                try:
                    inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, True)
                except Exception as e:
                    logger.error(f"run_components_fill: fetch error for {t} {f}: {e}")
                    counters["total"] -= 1
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                if inputs["df"] is None:
                    counters["total"] -= 1
                    continue
                fut = pool.submit({
                    "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                    "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                    "compute_confidence": True, "benchmark_df": inputs["benchmark_df"], "htf_df": inputs["htf_df"],
                    "collect_stats": True, "collect_records": True,
                })
                fut.add_done_callback(_on_done(f"{t} {f}"))
                submitted.append((t, f, fut))
        outcomes = await asyncio.gather(*(item[2] for item in submitted), return_exceptions=True)

    simulated: Dict[tuple, List[Dict]] = {}
    for (t, f, _), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_components_fill: backtest error for {t} {f}: {outcome!r}")
            continue
        _count, bt_history, _bars = outcome
        simulated[(t, f)] = (bt_history.get("__stats__") or {}).get("trades", [])

    def _pass(history: Dict, write: bool) -> List[Dict]:
        return [history_tools.fill_components(history, t, f, trades, apply=write)
                for (t, f), trades in simulated.items()]

    slots = _pass(load_signals_history(), False)  # dry pass: nothing is written
    filled = sum(s["filled"] for s in slots)

    backup_id = None
    applied = False
    if apply and filled:
        pre = history_backup.create_backup("pre-compfill", f"before filling confidence_components on {filled} backtest record(s)")
        history = load_signals_history()  # re-read: the backup took a moment
        slots = _pass(history, True)
        if sum(s["filled"] for s in slots):
            save_signals_history(history)
            applied = True
        backup_id = pre["id"]
        logger.info(f"[COMPFILL] confidence_components written to {sum(s['filled'] for s in slots)} backtest record(s) (backup {backup_id})")

    totals = {k: sum(s[k] for s in slots) for k in ("candidates", "filled", "already", "unmatched", "mismatch")}
    return {
        "slots": [s for s in slots if s["candidates"] or s["already"]],
        "totals": totals,
        "applied": applied,
        "backup_id": backup_id,
        "bar_coverage": bar_coverage,
    }


_ABLATION_WIN_TYPES = ("tp", "sl_after_tp1")  # same convention as state.WIN_EXIT_TYPES (sl_after_tp1 = partial win)


def _summarize_trades(trades: List[Dict]) -> Dict:
    """n / win rate / avg + total PnL (+ standard error of the average) for a
    list of simulated trades. pnl = moved_pct (unlevered % move, two-leg
    economics once TP1 was crossed)."""
    n = len(trades)
    if n == 0:
        return {"n": 0, "win_rate": 0.0, "avg_pnl": 0.0, "se": None, "total_pnl": 0.0,
                "exits": {"tp": 0, "sl_after_tp1": 0, "sl": 0, "cancelled": 0}}
    pnls = [float(t.get("moved_pct", 0.0)) for t in trades]
    avg = sum(pnls) / n
    se = None
    if n >= 2:
        var = sum((p - avg) ** 2 for p in pnls) / (n - 1)
        se = (var / n) ** 0.5
    exits = {"tp": 0, "sl_after_tp1": 0, "sl": 0, "cancelled": 0}
    for t in trades:
        exits[t.get("exit_type", "cancelled")] = exits.get(t.get("exit_type", "cancelled"), 0) + 1
    wins = sum(1 for t in trades if t.get("exit_type") in _ABLATION_WIN_TYPES)
    return {
        "n": n,
        "win_rate": round(wins / n, 4),
        "avg_pnl": round(avg, 4),
        "se": round(se, 4) if se is not None else None,
        "total_pnl": round(sum(pnls), 4),
        "exits": exits,
    }


def _ablation_variants(base: Dict[str, bool]) -> List[tuple]:
    """(name, full flag dict) for every variant run by !filtersim: the live
    baseline, each filter flipped one at a time (-x = switched off, +x = switched
    on when it is currently off), the "trend cluster" (frama+slope+chop+htf: four
    answers to the same "is there a trend?" question) off together, and
    everything off (raw A/U triggers only)."""
    variants: List[tuple] = [("baseline", dict(base))]
    for k in FILTER_KEYS:
        flags = dict(base)
        flags[k] = not base[k]
        variants.append((("-" if base[k] else "+") + k, flags))
    cluster = [k for k in ("frama", "slope", "chop", "htf") if base[k]]
    if len(cluster) >= 2:
        flags = dict(base)
        for k in cluster:
            flags[k] = False
        variants.append(("-trend_cluster(" + "+".join(cluster) + ")", flags))
    variants.append(("no_filters", {k: False for k in FILTER_KEYS}))
    return variants


async def run_filter_ablation(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 3000,
                              progress: Optional[Callable[[int, int, str], None]] = None,
                              workers: Optional[int] = None) -> Dict:
    """Filter ablation on real historical OHLCV: the same dry-run
    backtest_history() once per variant (see _ablation_variants) per
    ticker/tf, sharing one fetched df per ticker/tf. Answers "is this filter
    earning its keep?" - if switching a filter off leaves avg_pnl about the same
    (or better) and adds trades, it is only costing opportunities.

    Same plumbing as run_tp1_mode_comparison()/run_component_backtest() (process
    pool, no network in workers, never writes signals_history.json). Live
    ENTRY_BLOCK switches are not applied (same as the other backtests).

    Caveats worth keeping in mind when reading the numbers:
      - TP/SL calibration in dry runs reads the on-disk live history (as_of
        filtered), so it is identical for every variant - the comparison is
        apples-to-apples - but bars older than the live history use fallback TP/SL.
      - Spread (live order-book only) cannot be backtested and is not a variant.
      - avg_pnl carries a standard error (se); differences within ~2 se are noise.

    Returns:
        {
          "bar_coverage": [...],
          "base_flags": {filter: enabled},
          "variants": [{"name", "flags", "total": summary, "by_track": {"a": summary, "u": summary},
                        "delta": {"n", "avg_pnl", "total_pnl"}  # vs baseline (absent on baseline)
                       }, ...],
          "funnel": {"a_long": {"triggers", "passed", "blocked_by": {...}, "sole": {...}}, ...},
        }
    funnel is measured on the baseline variant, summed over the scope.
    """
    base = current_filter_flags()
    variants = _ablation_variants(base)
    counters = {"done": 0, "total": len(tickers) * len(tfs) * len(variants)}
    bar_coverage: List[Dict] = []
    submitted: List[tuple] = []  # (variant_name, future)

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
                try:
                    inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                except Exception as e:
                    logger.error(f"run_filter_ablation: fetch error for {t} {f}: {e}")
                    counters["total"] -= len(variants)
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                if inputs["df"] is None:
                    counters["total"] -= len(variants)
                    continue

                for name, flags in variants:
                    fut = pool.submit({
                        "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                        "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                        "compute_confidence": False, "benchmark_df": None, "htf_df": inputs["htf_df"],
                        "filter_overrides": flags, "collect_stats": True,
                    })
                    fut.add_done_callback(_on_done(f"{t} {f} {name}"))
                    submitted.append((name, fut))

        outcomes = await asyncio.gather(*(item[1] for item in submitted), return_exceptions=True)

    trades_by_variant: Dict[str, List[Dict]] = {name: [] for name, _ in variants}
    funnel: Dict[str, Dict] = {}
    for (name, _), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_filter_ablation: backtest error for variant {name}: {outcome!r}")
            continue
        _count, history, _bars = outcome
        stats = history.pop("__stats__", None) or {}
        trades_by_variant[name].extend(stats.get("trades", []))
        if name == "baseline":
            for key, fl in (stats.get("funnel") or {}).items():
                agg = funnel.setdefault(key, {
                    "triggers": 0, "passed": 0,
                    "blocked_by": {k: 0 for k in FILTER_KEYS}, "sole": {k: 0 for k in FILTER_KEYS},
                })
                agg["triggers"] += fl["triggers"]
                agg["passed"] += fl["passed"]
                for k in FILTER_KEYS:
                    agg["blocked_by"][k] += fl["blocked_by"].get(k, 0)
                    agg["sole"][k] += fl["sole"].get(k, 0)

    out_variants: List[Dict] = []
    base_total: Optional[Dict] = None
    for name, flags in variants:
        trades = trades_by_variant[name]
        total = _summarize_trades(trades)
        entry = {
            "name": name,
            "flags": flags,
            "total": total,
            "by_track": {trk: _summarize_trades([t for t in trades if t.get("track") == trk]) for trk in _cfg.TRACKS},
        }
        if name == "baseline":
            base_total = total
        elif base_total is not None:
            entry["delta"] = {
                "n": total["n"] - base_total["n"],
                "avg_pnl": round(total["avg_pnl"] - base_total["avg_pnl"], 4),
                "total_pnl": round(total["total_pnl"] - base_total["total_pnl"], 4),
            }
        out_variants.append(entry)

    return {"bar_coverage": bar_coverage, "base_flags": base, "variants": out_variants, "funnel": funnel}

# ---------------------------------------------------------------------
# Auto-tuner: best filter set per (ticker, timeframe)
# ---------------------------------------------------------------------
def trigger_vol_value(t: Dict, metric: str = "bar") -> Optional[float]:
    """Value of one volume metric on a trigger-table row (None = not measurable)."""
    vm = t.get("vm")
    if isinstance(vm, dict):
        return vm.get(metric)
    return t.get("vol_ratio") if metric == "bar" else None


def replay_filter_set(triggers: List[Dict], flags: Dict[str, bool], tf: str,
                      cooldown: Optional[int] = None, min_vol_ratio: Optional[float] = None,
                      vol_metric: str = "bar", cooldown_after_sl: Optional[int] = None) -> List[Dict]:
    """The trades a backtest with `flags` would have taken, rebuilt from a
    trigger table (backtest_history(trigger_table=True) -> stats["trades"]).
    A trigger is taken when it is past the loop's start bar, its track is free
    (one position per track + cooldown, exactly like the backtest) and none of
    the ENABLED filters rejected it. `triggers` must be in backtest loop order
    (by bar, then A-long, A-short, U-long, U-short), which is how they are recorded.

    min_vol_ratio / vol_metric - the low-volume gate: a trigger whose recorded value of
    that metric (trigger_vol_value) is
    below it is rejected like a failed filter (it does NOT occupy the track, so
    the next trigger can take its place - exactly what the live gate does). A
    trigger with no ratio (baseline not available) passes. None = gate off.

    cooldown_after_sl - cooldown after a trade that closed at its original stop
    (exit_type "sl"). None = config.COOLDOWN_AFTER_SL_BARS when `cooldown` is also
    None, else the same as `cooldown` (an explicit cooldown sweep stays uniform)."""
    cd = _cfg.COOLDOWN_BARS if cooldown is None else cooldown
    if cooldown_after_sl is not None:
        cd_sl = cooldown_after_sl
    else:
        cd_sl = _cfg.COOLDOWN_AFTER_SL_BARS if cooldown is None else cd
    start = max(50, _cfg.HURST_WINDOW.get(tf, 100) + 10) if flags.get("hurst") else 50
    enabled = [k for k in FILTER_KEYS if flags.get(k)]
    next_free: Dict[str, int] = {}
    taken: List[Dict] = []
    for t in triggers:
        if t["idx"] < start or t["idx"] < next_free.get(t["track"], -1):
            continue
        fails = t["fails"]
        if any(k in fails for k in enabled):
            continue
        if min_vol_ratio is not None and not volume_gate.passes(trigger_vol_value(t, vol_metric), min_vol_ratio):
            continue
        taken.append(t)
        next_free[t["track"]] = t["exit_idx"] + (cd_sl if t.get("exit_type") == "sl" else cd)
    return taken


def _net_pnls(trades: List[Dict], fee_pct: float) -> List[float]:
    return [float(t["moved_pct"]) - fee_pct for t in trades]


def _window_stats(trades: List[Dict], fee_pct: float) -> Dict:
    pn = _net_pnls(trades, fee_pct)
    n = len(pn)
    return {"n": n, "total": round(sum(pn), 4), "avg": round(sum(pn) / n, 4) if n else 0.0}


def choose_filter_set(triggers: List[Dict], tf: str, current: Dict[str, bool], cutoff_idx: Optional[int],
                      fee_pct: float, min_train: int, min_test: int, min_gain_se: float,
                      validate: bool = True) -> Dict:
    """Exhaustive search over all 2^len(FILTER_KEYS) filter sets for one pair/tf.

    Picks the set with the highest net total PnL (moved_pct minus fee_pct per
    trade) on the training window (trades entered before cutoff_idx; the whole
    history when validate=False). The pick replaces `current` only if
      - it has at least min_train trades in the training window,
      - its training gain over `current` exceeds min_gain_se standard errors
        (noise of the trades the two sets don't share), and
      - (validate=True) it has at least min_test trades in the test window and
        does not do worse there than `current`.
    Ties go to the set with more filters on (a filter that costs nothing stays on).
    """
    import itertools
    if not validate:
        cutoff_idx = None

    def split(trades):
        if cutoff_idx is None:
            return trades, []
        return ([t for t in trades if t["idx"] < cutoff_idx], [t for t in trades if t["idx"] >= cutoff_idx])

    def evaluate(flags):
        trades = replay_filter_set(triggers, flags, tf)
        tr, te = split(trades)
        return trades, tr, te

    cur_trades, cur_tr, cur_te = evaluate(current)
    cur_train_total = sum(_net_pnls(cur_tr, fee_pct))

    best = None  # (train_total, n_on, flags, trades, tr, te)
    for combo in itertools.product((False, True), repeat=len(FILTER_KEYS)):
        flags = dict(zip(FILTER_KEYS, combo))
        trades, tr, te = evaluate(flags)
        if len(tr) < min_train:
            continue
        total = sum(_net_pnls(tr, fee_pct))
        key = (round(total, 9), sum(combo))
        if best is None or key > (round(best[0], 9), best[1]):
            best = (total, sum(combo), flags, trades, tr, te)

    result: Dict = {
        "current": dict(current),
        "current_stats": {"train": _window_stats(cur_tr, fee_pct), "test": _window_stats(cur_te, fee_pct),
                          "all": _window_stats(cur_trades, fee_pct)},
        "n_triggers": len(triggers),
        "validated": validate,
        "best": None, "best_stats": None,
        "chosen": dict(current), "changed": False, "reason": "",
    }
    if best is None:
        result["reason"] = f"no filter set reaches {min_train} trades in the training window"
        return result

    b_total, _n_on, b_flags, b_trades, b_tr, b_te = best
    result["best"] = b_flags
    result["best_stats"] = {"train": _window_stats(b_tr, fee_pct), "test": _window_stats(b_te, fee_pct),
                            "all": _window_stats(b_trades, fee_pct)}
    if b_flags == current:
        result["reason"] = "current set is already the best"
        return result

    # Is the improvement bigger than noise? Compare the trades only one of the two sets takes.
    key = lambda t: (t["idx"], t["track"], t["side"])
    cur_keys = {key(t) for t in cur_tr}
    best_keys = {key(t) for t in b_tr}
    diff = [t for t in cur_tr if key(t) not in best_keys] + [t for t in b_tr if key(t) not in cur_keys]
    gain = b_total - cur_train_total
    if diff:
        pn = _net_pnls(diff, fee_pct)
        mean = sum(pn) / len(pn)
        sd = (sum((x - mean) ** 2 for x in pn) / max(len(pn) - 1, 1)) ** 0.5
        noise = sd * (len(pn) ** 0.5)
    else:
        noise = 0.0
    if gain <= min_gain_se * noise or gain <= 0:
        result["reason"] = (f"gain {gain:+.2f}% on the training window is within noise "
                            f"(needs > {min_gain_se * noise:.2f}%)")
        return result
    if validate:
        if len(b_te) < min_test:
            result["reason"] = f"only {len(b_te)} trades in the test window (needs {min_test})"
            return result
        b_test_total = sum(_net_pnls(b_te, fee_pct))
        cur_test_total = sum(_net_pnls(cur_te, fee_pct))
        # The test window must confirm the gain, not merely avoid a loss: the
        # winner of 256 candidates is biased upward on the training data, so
        # a result that is only "not worse" out-of-sample is mostly luck.
        test_gain = b_test_total - cur_test_total
        te_diff = [t for t in cur_te if key(t) not in {key(x) for x in b_te}] + \
                  [t for t in b_te if key(t) not in {key(x) for x in cur_te}]
        if te_diff:
            tpn = _net_pnls(te_diff, fee_pct)
            tmean = sum(tpn) / len(tpn)
            tsd = (sum((x - tmean) ** 2 for x in tpn) / max(len(tpn) - 1, 1)) ** 0.5
            test_noise = tsd * (len(tpn) ** 0.5)
        else:
            test_noise = 0.0
        if test_gain <= _cfg.AUTOTUNE_MIN_TEST_GAIN_SE * test_noise or test_gain <= 0:
            result["reason"] = (f"did not hold up on the test window ({b_test_total:+.2f}% vs "
                                f"{cur_test_total:+.2f}% for the current set)")
            return result
    result["chosen"] = dict(b_flags)
    result["changed"] = True
    result["reason"] = "better on the training window" + (" and held up on the test window" if validate else "")
    return result


async def run_filter_autotune(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 3000,
                              progress: Optional[Callable[[int, int, str], None]] = None,
                              workers: Optional[int] = None, validate: bool = True,
                              fee_pct: Optional[float] = None, apply: bool = False,
                              checks: bool = True, wf_mode: str = "robust") -> Dict:
    """Finds the best filter set for every (ticker, tf): one trigger-table backtest
    each (shared fetched data), then choose_filter_set() over all 256 sets.
    With apply=False nothing is written (preview); with apply=True the changed
    sets are pinned via config.apply_filter_overrides (the previous state is kept
    for config.revert_filter_overrides).

    checks - every proposal of choose_filter_set() must also pass autotune_checks.verify_choice():
    each changed filter flipped alone must help in BOTH the early and the late window (a change
    that fails is dropped), and the walk-forward of the tuning policy for that pair/timeframe must
    be "robust" (wf_mode="robust") or at least not "not_robust" (wf_mode="not_worse"). A proposal
    that fails is NOT applied ("changed" is False, result["checks"] says why, "proposed" keeps it).
    Skipped when validate=False (the "full" mode: no out-of-sample guard at all).

    Returns {"fee_pct", "validate", "checks", "wf_mode", "bar_coverage",
             "results": {ticker: {tf: choose_filter_set(...) [+ "proposed", "checks"]}},
             "assignments": {ticker: {tf: flags}}  # only the pairs/tfs whose set changed
             "meta": {ticker: {tf: {...}}}, "applied": bool}
    """
    use_checks = bool(checks and validate)
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else fee_pct
    counters = {"done": 0, "total": len(tickers) * len(tfs)}
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []  # pairs/tfs that produced no result, with the reason
    submitted: List[tuple] = []  # (ticker, tf, bars, future)
    off = {k: False for k in FILTER_KEYS}  # start at bar 50: hurst's longer warm-up is handled in the replay

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
                try:
                    inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                except Exception as e:
                    logger.error(f"run_filter_autotune: fetch error for {t} {f}: {e}")
                    skipped.append({"ticker": t, "tf": f, "reason": f"data fetch failed: {e}"})
                    counters["total"] -= 1
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                if inputs["df"] is None:
                    skipped.append({"ticker": t, "tf": f,
                                    "reason": f"not enough history (got {inputs['bars_fetched']} bars)"})
                    counters["total"] -= 1
                    continue
                fut = pool.submit({
                    "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                    "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                    "compute_confidence": False, "benchmark_df": None, "htf_df": inputs["htf_df"],
                    "filter_overrides": off, "collect_stats": True, "trigger_table": True,
                })
                fut.add_done_callback(_on_done(f"{t} {f}"))
                submitted.append((t, f, len(inputs["df"]), fut))

        outcomes = await asyncio.gather(*(item[3] for item in submitted), return_exceptions=True)

    results: Dict[str, Dict] = {}
    assignments: Dict[str, Dict] = {}
    meta: Dict[str, Dict] = {}
    now = int(time.time())
    for (t, f, n_bars, _fut), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_filter_autotune: backtest error for {t} {f}: {outcome!r}")
            skipped.append({"ticker": t, "tf": f, "reason": f"backtest failed: {outcome!r}"})
            continue
        _count, history, _bars = outcome
        stats = history.pop("__stats__", None) or {}
        triggers = stats.get("trades", [])
        first_idx = 50
        last_idx = n_bars - _cfg.MAX_HOLD_BARS
        cutoff = first_idx + int((last_idx - first_idx) * _cfg.AUTOTUNE_TRAIN_FRACTION)
        current = current_filter_flags(t, f)
        res = choose_filter_set(
            triggers, f, current, cutoff, fee,
            _cfg.AUTOTUNE_MIN_TRAIN_TRADES, _cfg.AUTOTUNE_MIN_TEST_TRADES, _cfg.AUTOTUNE_MIN_GAIN_SE,
            validate=validate)
        if use_checks and res["changed"]:
            from autotune_checks import verify_choice  # imports signals/walk_forward: keep it lazy
            try:
                chk = await asyncio.to_thread(verify_choice, triggers, f, current, res, cutoff, fee,
                                              first_idx, last_idx, wf_mode)
            except Exception as e:
                logger.error(f"run_filter_autotune: checks failed for {t} {f}: {e}", exc_info=True)
                chk = {"proposed": dict(res["chosen"]), "decision": "keep", "blocked_by": "error",
                       "reason": f"the checks could not run ({e})", "flips": [], "accepted": [], "dropped": [],
                       "trimmed": None, "walk_forward": None, "final": dict(current), "final_stats": None}
            res["proposed"], res["checks"] = chk["proposed"], chk
            if chk["decision"] == "apply":
                res["chosen"], res["best"], res["best_stats"] = chk["final"], chk["final"], chk["final_stats"]
                res["reason"] = chk["reason"]
            else:
                res["chosen"], res["changed"] = dict(current), False
                res["reason"] = f"proposal blocked - {chk['reason']}"
        results.setdefault(t, {})[f] = res
        if res["changed"]:
            assignments.setdefault(t, {})[f] = res["chosen"]
            meta.setdefault(t, {})[f] = {
                "at": now, "bars": n_bars, "fee_pct": fee, "validated": validate,
                "train": res["best_stats"]["train"], "test": res["best_stats"]["test"],
                "previous_all": res["current_stats"]["all"], "new_all": res["best_stats"]["all"],
            }
    applied = False
    if apply and assignments:
        _cfg.apply_filter_overrides(assignments, meta)
        applied = True
    return {"fee_pct": fee, "validate": validate, "checks": use_checks, "wf_mode": wf_mode,
            "bar_coverage": bar_coverage, "skipped": skipped,
            "results": results, "assignments": assignments, "meta": meta, "applied": applied}


# ---------------------------------------------------------------------
# Low-volume gate auto-tuner: best volume-ratio threshold per (ticker, timeframe)
# ---------------------------------------------------------------------
def volume_threshold_grid() -> List[float]:
    """Thresholds tried by the auto-tuner (VOLFIT_GRID_MIN..MAX step VOLFIT_GRID_STEP)."""
    lo, hi, step = _cfg.VOLFIT_GRID_MIN, _cfg.VOLFIT_GRID_MAX, _cfg.VOLFIT_GRID_STEP
    n = int(round((hi - lo) / step))
    return [round(lo + i * step, 4) for i in range(n + 1)]


def _is_weekend_ts(ts_ms: Optional[int]) -> bool:
    """Saturday/Sunday in UTC (crypto has no exchange holidays; UTC is the one clock
    every venue shares)."""
    if ts_ms is None:
        return False
    return datetime.fromtimestamp(int(ts_ms) / 1000, tz=timezone.utc).weekday() >= 5


def _scan_volume_metric(triggers: List[Dict], tf: str, flags: Dict[str, bool], metric: str,
                        base_tr: List[Dict], base_te: List[Dict], split, fee_pct: float, gain_k: float) -> Dict:
    """Threshold grid of ONE metric on top of the live filter set (training window
    only decides eligibility). Returns {"rows", "best" (the row picked on the training
    window, or None), "why"}; rows still carry the test-window numbers so the winner
    can be judged afterwards - but nothing here looks at them to choose."""
    min_bt = _cfg.VOLFIT_MIN_BLOCKED_TRAIN
    rows: List[Dict] = []
    for thr in volume_threshold_grid():
        trades = replay_filter_set(triggers, flags, tf, min_vol_ratio=thr, vol_metric=metric)
        tr, te = split(trades)
        gain_tr, noise_tr = _diff_gain_noise(base_tr, tr, fee_pct)
        gain_te, noise_te = _diff_gain_noise(base_te, te, fee_pct)
        rows.append({
            "threshold": thr,
            "n_all": len(trades),
            "blocked_train": sum(1 for t in base_tr if not volume_gate.passes(trigger_vol_value(t, metric), thr)),
            "blocked_test": sum(1 for t in base_te if not volume_gate.passes(trigger_vol_value(t, metric), thr)),
            "gain_train": round(gain_tr, 4), "gain_test": round(gain_te, 4),
            "_noise_train": noise_tr, "_noise_test": noise_te, "_trades": (tr, te, trades),
        })

    for i, r in enumerate(rows):
        nb = [rows[j] for j in (i - 1, i + 1) if 0 <= j < len(rows)]
        r["smooth"] = round((r["gain_train"] + sum(x["gain_train"] for x in nb)) / (1 + len(nb)), 4)
        r["plateau"] = all(x["gain_train"] > 0 for x in nb)
        r["eligible"] = bool(
            r["gain_train"] > 0 and r["gain_train"] > gain_k * r["_noise_train"]
            and r["blocked_train"] >= min_bt and r["plateau"])

    # Among the eligible thresholds, take the LEAST aggressive one that still captures
    # most of the best gain: once the gain curve is flat, a higher threshold only
    # blocks more trades for the same result (and its "best" is mostly noise).
    eligible = [r for r in rows if r["eligible"]]
    best = None
    if eligible:
        top_smooth = max(r["smooth"] for r in eligible)
        near_top = [r for r in eligible if r["smooth"] >= _cfg.VOLFIT_NEAR_BEST_SHARE * top_smooth]
        best = min(near_top, key=lambda r: r["threshold"])
    why = ""
    if best is None:
        top = max(rows, key=lambda r: r["gain_train"])
        why = (f"no threshold beats noise with a stable neighbourhood on the training window "
               f"(best single point {top['threshold']:.2f}: {top['gain_train']:+.2f}%, "
               f"blocks {top['blocked_train']} trades)")
    return {"rows": rows, "best": best, "why": why}


def choose_volume_rule(triggers: List[Dict], tf: str, flags: Dict[str, bool], cutoff_idx: Optional[int],
                       fee_pct: float, current: Optional[Dict] = None, validate: bool = True,
                       metrics: Optional[List[str]] = None, tf_ms: Optional[int] = None) -> Dict:
    """Picks the volume METRIC and threshold for one pair/timeframe from its trigger table.

    The baseline is what the live filter set `flags` takes WITHOUT the gate. For every
    metric (volume_gate.METRICS that the live window can compute) every threshold of
    volume_threshold_grid() is replayed on top of it (replay_filter_set) and scored by
    the change in NET total PnL (moved_pct minus fee_pct per trade), split into a train
    window (trades entered before cutoff_idx) and a test window. The sample is small and
    trying several metrics x ~13 thresholds makes the best-looking one biased upward,
    so the guards are strict:

      - the gain must exceed (AUTOTUNE_MIN_GAIN_SE + VOLFIT_METRIC_SE_STEP x (M-1)) x noise,
        M = number of metrics tried (noise = spread of the trades only one of the two
        variants takes, as in choose_filter_set) - the more candidates, the higher the bar;
      - it must block at least VOLFIT_MIN_BLOCKED_TRAIN trades in the train window;
      - PLATEAU: its neighbouring thresholds must gain too; among the eligible ones the
        LOWEST threshold within VOLFIT_NEAR_BEST_SHARE of the best 3-point-average gain wins;
      - ONE winner overall (the metric with the highest training gain) is tested on the
        test window - no second chances with the runner-up - and must block at least
        VOLFIT_MIN_BLOCKED_TEST trades there and gain more than
        (VOLFIT_MIN_TEST_GAIN_SE + VOLFIT_METRIC_SE_STEP x (M-1)) x noise (validate=True).

    No candidate passes -> recommended {"metric": <current metric>, "threshold": 0.0}: the
    gate is OFF for this pair/timeframe. Too few trades carry any value to judge ->
    recommended None (leave as is).

    `current` = {"metric", "threshold"} in force now (threshold 0 = off).
    Returns {"current", "recommended", "changed", "reason", "metrics": {m: {...}},
    "rows" (of the winner, else of the best-looking metric), "base_stats",
    "chosen_stats", "by_daytype", "weekend_blocked", ...}.
    """
    cur = {"metric": (current or {}).get("metric", "bar"), "threshold": float((current or {}).get("threshold", 0.0))}
    min_bt, min_be = _cfg.VOLFIT_MIN_BLOCKED_TRAIN, _cfg.VOLFIT_MIN_BLOCKED_TEST
    if not validate:
        cutoff_idx = None

    candidates = [m for m in (metrics or list(volume_gate.METRICS)) if m in volume_gate.METRICS]
    unavailable: Dict[str, str] = {}
    if tf_ms:
        for m in list(candidates):
            if not volume_gate.metric_available(m, tf_ms):
                candidates.remove(m)
                unavailable[m] = "needs more weeks of history than the live window holds on this timeframe"
    n_m = max(len(candidates), 1)
    extra = _cfg.VOLFIT_METRIC_SE_STEP * (n_m - 1)
    gain_k = _cfg.AUTOTUNE_MIN_GAIN_SE + extra
    test_k = _cfg.VOLFIT_MIN_TEST_GAIN_SE + extra

    def split(trades):
        if cutoff_idx is None:
            return trades, []
        return ([t for t in trades if t["idx"] < cutoff_idx], [t for t in trades if t["idx"] >= cutoff_idx])

    base = replay_filter_set(triggers, flags, tf)
    base_tr, base_te = split(base)
    wk = [t for t in base if _is_weekend_ts(t.get("ts"))]
    wd = [t for t in base if not _is_weekend_ts(t.get("ts"))]
    counts = {m: sum(1 for t in base if trigger_vol_value(t, m) is not None) for m in candidates}

    result: Dict = {
        "current": {"metric": cur["metric"], "threshold": round(cur["threshold"], 4)},
        "n_triggers": len(triggers), "n_base_trades": len(base),
        "n_with_ratio": counts.get("bar", max(counts.values(), default=0)),
        "validated": validate, "metrics_tried": candidates, "metrics_unavailable": unavailable,
        "gain_k": round(gain_k, 2), "test_k": round(test_k, 2),
        "base_stats": {"train": _window_stats(base_tr, fee_pct), "test": _window_stats(base_te, fee_pct),
                       "all": _window_stats(base, fee_pct)},
        # does the "weekends are worse" idea hold for the trades this pair actually takes?
        "by_daytype": {"weekend": _window_stats(wk, fee_pct), "weekday": _window_stats(wd, fee_pct)},
        "metrics": {}, "rows": [], "recommended": None, "changed": False, "reason": "",
        "chosen_stats": None, "weekend_blocked": None,
    }
    usable = [m for m in candidates if counts[m] >= min_bt]
    if not usable:
        result["reason"] = (f"too few trades carry a volume value (needs {min_bt}+ per metric) - "
                            f"too little history to judge, left as is")
        return result

    scans = {m: _scan_volume_metric(triggers, tf, flags, m, base_tr, base_te, split, fee_pct, gain_k) for m in usable}
    for m, sc in scans.items():
        b = sc["best"]
        result["metrics"][m] = {
            "n_with_value": counts[m],
            "best_threshold": b["threshold"] if b else None,
            "best_gain_train": b["gain_train"] if b else None,
            "best_smooth": b["smooth"] if b else None,
            "top_point": max(sc["rows"], key=lambda r: r["gain_train"])["threshold"],
            "top_gain_train": max(r["gain_train"] for r in sc["rows"]),
            "why": sc["why"],
        }

    # ONE winner across metrics, by training evidence only (smoothed gain)
    winners = [(m, sc["best"]) for m, sc in scans.items() if sc["best"] is not None]
    win_m, best = (max(winners, key=lambda w: w[1]["smooth"]) if winners else (None, None))
    show_m = win_m or max(scans, key=lambda m: result["metrics"][m]["top_gain_train"])
    why_not = ""
    if best is None:
        why_not = "; ".join(f"[{m}] {scans[m]['why']}" for m in scans)
    elif validate:
        if best["blocked_test"] < min_be:
            why_not = (f"[{win_m}] {best['threshold']:.2f} blocks only {best['blocked_test']} trades in the test "
                       f"window (needs {min_be}) - cannot be confirmed")
            best = None
        elif best["gain_test"] <= 0 or best["gain_test"] <= test_k * best["_noise_test"]:
            why_not = (f"[{win_m}] {best['threshold']:.2f} did not hold up on the test window "
                       f"({best['gain_test']:+.2f}% vs {best['gain_train']:+.2f}% in training)")
            best = None

    for m, sc in scans.items():
        for r in sc["rows"]:
            tr_t, te_t, all_t = r.pop("_trades")
            r.pop("_noise_train"), r.pop("_noise_test")
            r["_stats"] = {"train": _window_stats(tr_t, fee_pct), "test": _window_stats(te_t, fee_pct),
                           "all": _window_stats(all_t, fee_pct)}
    result["rows"] = [{k: v for k, v in r.items() if k != "_stats"} for r in scans[show_m]["rows"]]
    result["rows_metric"] = show_m
    for m, sc in scans.items():
        result["metrics"][m]["rows"] = [{k: v for k, v in r.items() if k != "_stats"} for r in sc["rows"]]

    # reference for the "how many weekend trades does it remove" line
    ref_m = win_m if best is not None else cur["metric"]
    ref_thr = best["threshold"] if best is not None else (cur["threshold"] or float(_cfg.VOLUME_GATE["threshold"]))
    gone = [t for t in base if not volume_gate.passes(trigger_vol_value(t, ref_m), ref_thr)]
    result["weekend_blocked"] = {"metric": ref_m, "threshold": ref_thr, "blocked": len(gone),
                                 "weekend": sum(1 for t in gone if _is_weekend_ts(t.get("ts")))}

    if best is None:
        result["recommended"] = {"metric": cur["metric"], "threshold": 0.0}
        result["changed"] = cur["threshold"] > 0
        result["reason"] = why_not + " - gate stays OFF for this pair/timeframe"
        return result

    result["recommended"] = {"metric": win_m, "threshold": best["threshold"]}
    result["changed"] = win_m != cur["metric"] or abs(best["threshold"] - cur["threshold"]) > 1e-9
    result["chosen_stats"] = next(r["_stats"] for r in scans[win_m]["rows"] if r["threshold"] == best["threshold"])
    result["reason"] = (f"[{win_m}] {best['threshold']:.2f}: blocks {best['blocked_train']} trades in training "
                        f"({best['gain_train']:+.2f}%)"
                        + (f", confirmed on the test window ({best['gain_test']:+.2f}%)" if validate else "")
                        + (f"; best of {len(scans)} metrics" if len(scans) > 1 else ""))
    return result


async def run_volume_autotune(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 3000,
                              progress: Optional[Callable[[int, int, str], None]] = None,
                              workers: Optional[int] = None, validate: bool = True,
                              fee_pct: Optional[float] = None, apply: bool = False,
                              metrics: Optional[List[str]] = None) -> Dict:
    """Finds the low-volume gate metric + threshold for every (ticker, tf): one
    trigger-table backtest each (shared fetched data, the pair's CURRENT filter set
    decides which triggers are taken), then choose_volume_rule(). `metrics` limits the
    candidates (default: all of volume_gate.METRICS). With apply=False nothing is
    written (preview); with apply=True the changed rules are pinned via
    config.apply_volume_thresholds (previous state kept for revert).

    The gate's own on/off switch is NOT touched - pins are inert while the gate is off.

    Returns {"fee_pct", "validate", "gate_enabled", "baseline_days", "bar_coverage",
             "skipped", "results": {ticker: {tf: choose_volume_rule(...)}},
             "assignments": {ticker: {tf: {"metric", "threshold"}}}, "meta": {...}, "applied": bool}
    """
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else fee_pct
    baseline_days = _cfg.VOLUME_GATE["baseline_days"]
    gate_enabled = bool(_cfg.VOLUME_GATE["enabled"])
    counters = {"done": 0, "total": len(tickers) * len(tfs)}
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []
    submitted: List[tuple] = []  # (ticker, tf, bars, future)
    off = {k: False for k in FILTER_KEYS}  # the filter set is applied in the replay, like autotune
    tf_ms_by_pair: Dict[tuple, int] = {}

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
                try:
                    inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                except Exception as e:
                    logger.error(f"run_volume_autotune: fetch error for {t} {f}: {e}")
                    skipped.append({"ticker": t, "tf": f, "reason": f"data fetch failed: {e}"})
                    counters["total"] -= 1
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                if inputs["df"] is None:
                    skipped.append({"ticker": t, "tf": f,
                                    "reason": f"not enough history (got {inputs['bars_fetched']} bars)"})
                    counters["total"] -= 1
                    continue
                tf_ms_by_pair[(t, f)] = volume_gate.infer_tf_ms(inputs["df"])
                fut = pool.submit({
                    "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                    "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                    "compute_confidence": False, "benchmark_df": None, "htf_df": inputs["htf_df"],
                    "filter_overrides": off, "collect_stats": True, "trigger_table": True,
                    "volume_baseline_days": baseline_days,
                })
                fut.add_done_callback(_on_done(f"{t} {f}"))
                submitted.append((t, f, len(inputs["df"]), fut))

        outcomes = await asyncio.gather(*(item[3] for item in submitted), return_exceptions=True)

    results: Dict[str, Dict] = {}
    assignments: Dict[str, Dict] = {}
    meta: Dict[str, Dict] = {}
    now = int(time.time())
    for (t, f, n_bars, _fut), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_volume_autotune: backtest error for {t} {f}: {outcome!r}")
            skipped.append({"ticker": t, "tf": f, "reason": f"backtest failed: {outcome!r}"})
            continue
        _count, history, _bars = outcome
        stats = history.pop("__stats__", None) or {}
        triggers = stats.get("trades", [])
        first_idx = 50
        last_idx = n_bars - _cfg.MAX_HOLD_BARS
        cutoff = first_idx + int((last_idx - first_idx) * _cfg.AUTOTUNE_TRAIN_FRACTION)
        # what is in force now: the pinned/default threshold, or 0 while the gate is off
        _m_now, _thr_now = _cfg.volume_gate_rule(t, f)
        current = {"metric": _m_now, "threshold": _thr_now if gate_enabled else 0.0}
        res = choose_volume_rule(triggers, f, current_filter_flags(t, f), cutoff, fee, current,
                                 validate=validate, metrics=metrics, tf_ms=tf_ms_by_pair.get((t, f)))
        results.setdefault(t, {})[f] = res
        if res["changed"] and res["recommended"] is not None:
            assignments.setdefault(t, {})[f] = res["recommended"]
            meta.setdefault(t, {})[f] = {
                "at": now, "bars": n_bars, "fee_pct": fee, "validated": validate, "baseline_days": baseline_days,
                "metric": res["recommended"]["metric"],
                "train": res["base_stats"]["train"], "test": res["base_stats"]["test"],
                "previous_all": res["base_stats"]["all"],
                "new_all": (res["chosen_stats"] or res["base_stats"])["all"],
            }
    applied = False
    if apply and assignments:
        _cfg.apply_volume_thresholds(assignments, meta)
        applied = True
    return {"fee_pct": fee, "validate": validate, "gate_enabled": gate_enabled, "baseline_days": baseline_days,
            "bar_coverage": bar_coverage, "skipped": skipped, "results": results,
            "assignments": assignments, "meta": meta, "applied": applied}


# ---------------------------------------------------------------------
# Autopsy: what the indicators showed at losing signals and missed reversals
# ---------------------------------------------------------------------
async def run_autopsy(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 3000,
                      progress: Optional[Callable[[int, int, str], None]] = None,
                      workers: Optional[int] = None, fee_pct: Optional[float] = None,
                      pivot_atr_mult: float = 3.0) -> Dict:
    """Measurement only - nothing is changed or applied. One trigger-table backtest per
    (ticker, tf) with the per-bar indicator series; the pair's CURRENT filter set decides
    which triggers count as taken signals. autopsy.analyze_pair() then describes the losing
    signals and the missed reversals (swings of at least pivot_atr_mult x ATR).

    Returns {"fee_pct", "pivot_atr_mult", "train_fraction", "bar_coverage", "skipped",
             "results": {ticker: {tf: autopsy.analyze_pair(...)}}}
    """
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else fee_pct
    counters = {"done": 0, "total": len(tickers) * len(tfs)}
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []
    submitted: List[tuple] = []  # (ticker, tf, bars, future)
    off = {k: False for k in FILTER_KEYS}  # trigger table: every raw trigger, filters replayed below

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
                try:
                    inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                except Exception as e:
                    logger.error(f"run_autopsy: fetch error for {t} {f}: {e}")
                    skipped.append({"ticker": t, "tf": f, "reason": f"data fetch failed: {e}"})
                    counters["total"] -= 1
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                if inputs["df"] is None:
                    skipped.append({"ticker": t, "tf": f,
                                    "reason": f"not enough history (got {inputs['bars_fetched']} bars)"})
                    counters["total"] -= 1
                    continue
                fut = pool.submit({
                    "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                    "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                    "compute_confidence": False, "benchmark_df": None, "htf_df": inputs["htf_df"],
                    "filter_overrides": off, "collect_stats": True, "trigger_table": True,
                    "collect_series": True,
                })
                fut.add_done_callback(_on_done(f"{t} {f}"))
                submitted.append((t, f, len(inputs["df"]), fut))

        outcomes = await asyncio.gather(*(item[3] for item in submitted), return_exceptions=True)

    results: Dict[str, Dict] = {}
    for (t, f, n_bars, _fut), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_autopsy: backtest error for {t} {f}: {outcome!r}")
            skipped.append({"ticker": t, "tf": f, "reason": f"backtest failed: {outcome!r}"})
            continue
        _count, history, _bars = outcome
        stats = history.pop("__stats__", None) or {}
        series = stats.get("series")
        triggers = stats.get("trades", [])
        if not series:
            skipped.append({"ticker": t, "tf": f, "reason": "backtest returned no indicator series"})
            continue
        flags = current_filter_flags(t, f)
        taken = replay_filter_set(triggers, flags, f)
        first_idx = 50
        last_idx = n_bars - _cfg.MAX_HOLD_BARS
        cutoff = first_idx + int((last_idx - first_idx) * _cfg.AUTOTUNE_TRAIN_FRACTION)
        try:
            results.setdefault(t, {})[f] = autopsy.analyze_pair(
                series, triggers, taken, [k for k in FILTER_KEYS if flags.get(k)], fee, cutoff,
                atr_min=ATR_MIN, atr_max=ATR_MAX, chop_thr=CHOP_THRESHOLD.get(f, 61.8),
                pivot_atr_mult=pivot_atr_mult, flags=flags,
                tp1_frac=_cfg.TP1_SL_FRACTION, max_hold=_cfg.MAX_HOLD_BARS,
                replay=lambda fl, _trig=triggers, _tf=f: replay_filter_set(_trig, fl, _tf))
        except Exception as e:
            logger.error(f"run_autopsy: analysis error for {t} {f}: {e}", exc_info=True)
            skipped.append({"ticker": t, "tf": f, "reason": f"analysis failed: {e}"})
    return {"fee_pct": fee, "pivot_atr_mult": pivot_atr_mult, "train_fraction": _cfg.AUTOTUNE_TRAIN_FRACTION,
            "bar_coverage": bar_coverage, "skipped": skipped, "results": results}


# ---------------------------------------------------------------------
# Missed-reversal structure study: do the turns no signal caught share a structure?
# ---------------------------------------------------------------------
async def run_missedsim(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 3000,
                        progress: Optional[Callable[[int, int, str], None]] = None,
                        workers: Optional[int] = None, fee_pct: Optional[float] = None,
                        pivot_atr_mult: float = 3.0) -> Dict:
    """Measurement only - nothing is changed or applied. Same backtest as run_autopsy (one
    trigger-table run per ticker/tf with the per-bar series, the pair's CURRENT filter set
    decides which triggers are taken); missedsim.analyze_pair() then describes the market
    state at every confirmed swing and on a control sample of ordinary bars and asks which
    states mark turns AND would have paid as a plain bracket trade, in both the early and
    the late window.

    Returns {"fee_pct", "pivot_atr_mult", "train_fraction", "bar_coverage", "skipped",
             "results": {ticker: {tf: missedsim.analyze_pair(...)}}, "consistent": [...]}
    """
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else fee_pct
    counters = {"done": 0, "total": len(tickers) * len(tfs)}
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []
    submitted: List[tuple] = []  # (ticker, tf, bars, future)
    off = {k: False for k in FILTER_KEYS}

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
                try:
                    inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                except Exception as e:
                    logger.error(f"run_missedsim: fetch error for {t} {f}: {e}")
                    skipped.append({"ticker": t, "tf": f, "reason": f"data fetch failed: {e}"})
                    counters["total"] -= 1
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                if inputs["df"] is None:
                    skipped.append({"ticker": t, "tf": f,
                                    "reason": f"not enough history (got {inputs['bars_fetched']} bars)"})
                    counters["total"] -= 1
                    continue
                fut = pool.submit({
                    "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                    "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                    "compute_confidence": False, "benchmark_df": None, "htf_df": inputs["htf_df"],
                    "filter_overrides": off, "collect_stats": True, "trigger_table": True,
                    "collect_series": True,
                })
                fut.add_done_callback(_on_done(f"{t} {f}"))
                submitted.append((t, f, len(inputs["df"]), fut))

        outcomes = await asyncio.gather(*(item[3] for item in submitted), return_exceptions=True)

    results: Dict[str, Dict] = {}
    for (t, f, n_bars, _fut), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_missedsim: backtest error for {t} {f}: {outcome!r}")
            skipped.append({"ticker": t, "tf": f, "reason": f"backtest failed: {outcome!r}"})
            continue
        _count, history, _bars = outcome
        stats = history.pop("__stats__", None) or {}
        series = stats.get("series")
        triggers = stats.get("trades", [])
        if not series:
            skipped.append({"ticker": t, "tf": f, "reason": "backtest returned no indicator series"})
            continue
        flags = current_filter_flags(t, f)
        taken = replay_filter_set(triggers, flags, f)
        first_idx = 50
        last_idx = n_bars - _cfg.MAX_HOLD_BARS
        cutoff = first_idx + int((last_idx - first_idx) * _cfg.AUTOTUNE_TRAIN_FRACTION)
        try:
            results.setdefault(t, {})[f] = await asyncio.to_thread(
                missedsim.analyze_pair, series, triggers, taken, [k for k in FILTER_KEYS if flags.get(k)], fee,
                cutoff, ATR_MIN, ATR_MAX, CHOP_THRESHOLD.get(f, 61.8), pivot_atr_mult, _cfg.MAX_HOLD_BARS)
        except Exception as e:
            logger.error(f"run_missedsim: analysis error for {t} {f}: {e}", exc_info=True)
            skipped.append({"ticker": t, "tf": f, "reason": f"analysis failed: {e}"})
    return {"fee_pct": fee, "pivot_atr_mult": pivot_atr_mult, "train_fraction": _cfg.AUTOTUNE_TRAIN_FRACTION,
            "bar_coverage": bar_coverage, "skipped": skipped, "results": results,
            "consistent": missedsim.cross_consistency(results)}


# ---------------------------------------------------------------------
# Indicator optimizer: best indicator parameters per (ticker, timeframe)
# ---------------------------------------------------------------------
def _grid_values(spec: tuple) -> List:
    cast, lo, hi, step = spec
    n = int(round((hi - lo) / step))
    return [cast(round(lo + i * step, 6)) for i in range(n + 1)]


def sample_indicator_candidates(n: int, seed: int, include: Optional[Dict] = None) -> List[Dict]:
    """Up to `n` distinct parameter sets from INDICATOR_SPACE, Latin-hypercube style:
    every parameter's range is covered evenly, so a few dozen points still span the
    whole space (plain random sampling clumps). `include` (the live set) comes first.
    Deterministic for a given seed."""
    rng = np.random.default_rng(seed)
    grids = {k: _grid_values(spec) for k, spec in INDICATOR_SPACE.items()}
    out: List[Dict] = []
    seen = set()

    def add(c: Dict) -> None:
        key = tuple(c[k] for k in INDICATOR_SPACE)
        if key not in seen:
            seen.add(key)
            out.append(c)

    if include:
        add({k: include[k] for k in INDICATOR_SPACE})
    for _ in range(6):  # oversample + dedupe: collisions on the coarse grids must not leave us short
        if len(out) >= n:
            break
        m = max(2, (n - len(out)) * 2)
        cols = {}
        for k, g in grids.items():
            u = (rng.permutation(m) + rng.random(m)) / m
            cols[k] = [g[min(int(x * len(g)), len(g) - 1)] for x in u]
        for i in range(m):
            if len(out) >= n:
                break
            add({k: cols[k][i] for k in grids})
    return out[:n]


def indicator_neighbours(params: Dict) -> List[Dict]:
    """One step up and one step down in each searched parameter (the 'plateau'
    around a candidate); steps that leave the search range are dropped."""
    out: List[Dict] = []
    for k, (cast, lo, hi, step) in INDICATOR_SPACE.items():
        for d in (-step, step):
            v = cast(round(params[k] + d, 6))
            if lo <= v <= hi:
                out.append({**{kk: params[kk] for kk in INDICATOR_SPACE}, k: v})
    return out


def _trade_key(t: Dict) -> tuple:
    # moved_pct is part of the key: with different indicators the SAME bar can produce a
    # different trade, and that is not a "shared" trade that cancels out of the comparison.
    return (t["idx"], t["track"], t["side"], t["moved_pct"])


def _diff_gain_noise(base: List[Dict], other: List[Dict], fee_pct: float) -> Tuple[float, float]:
    """(total net PnL of `other` minus `base`, noise). Noise = sd of the trades only one of
    the two takes x sqrt(their count) - the same yardstick choose_filter_set() uses."""
    kb = {_trade_key(t) for t in base}
    ko = {_trade_key(t) for t in other}
    diff = [t for t in base if _trade_key(t) not in ko] + [t for t in other if _trade_key(t) not in kb]
    gain = sum(_net_pnls(other, fee_pct)) - sum(_net_pnls(base, fee_pct))
    if len(diff) < 2:
        return gain, 0.0
    pn = _net_pnls(diff, fee_pct)
    mean = sum(pn) / len(pn)
    sd = (sum((x - mean) ** 2 for x in pn) / (len(pn) - 1)) ** 0.5
    return gain, sd * (len(pn) ** 0.5)


def score_indicator_candidate(params: Dict, triggers: List[Dict], flags: Dict[str, bool], tf: str,
                              cutoff: int, burn_in: int, fee_pct: float) -> Dict:
    """Trades the live filter set `flags` would have taken on this candidate's trigger
    table, split into the train (before `cutoff`) and test window, with their stats."""
    usable = [t for t in triggers if t["idx"] >= burn_in]
    trades = replay_filter_set(usable, flags, tf)
    tr = [t for t in trades if t["idx"] < cutoff]
    te = [t for t in trades if t["idx"] >= cutoff]
    return {"params": dict(params), "trades": trades, "tr": tr, "te": te,
            "train": _window_stats(tr, fee_pct), "test": _window_stats(te, fee_pct),
            "all": _window_stats(trades, fee_pct)}


def _public_score(s: Dict) -> Dict:
    return {"params": s["params"], "train": s["train"], "test": s["test"], "all": s["all"]}


def judge_indicator_winner(cur: Dict, win: Dict, fee_pct: float, min_test: int,
                           min_gain_se: float, min_test_gain_se: float) -> Optional[str]:
    """None when the train-window winner `win` clears the first three gates against the
    live set `cur` (see choose_indicator_params); otherwise the reason it does not."""
    gain, noise = _diff_gain_noise(cur["tr"], win["tr"], fee_pct)
    if gain <= 0 or gain <= min_gain_se * noise:
        return (f"best candidate's gain {gain:+.2f}% on the training window is within noise "
                f"(needs > {min_gain_se * noise:.2f}%)")
    if len(win["te"]) < min_test:
        return f"only {len(win['te'])} trades in the test window (needs {min_test})"
    tgain, tnoise = _diff_gain_noise(cur["te"], win["te"], fee_pct)
    if tgain <= 0 or tgain <= min_test_gain_se * tnoise:
        return (f"did not hold up on the test window ({win['test']['total']:+.2f}% vs "
                f"{cur['test']['total']:+.2f}% for the live settings)")
    return None


def judge_plateau(cur: Dict, neighbours: List[Dict], min_train: int, min_share: float) -> Tuple[Optional[str], Dict]:
    """Gate 4: a real optimum has decent neighbours; a lucky spike does not. Needs enough
    neighbours with enough trades, `min_share` of them beating the live set on the train
    window, and their median test result not worse than the live set's."""
    valid = [n for n in neighbours if n["train"]["n"] >= min_train]
    info: Dict = {"n": len(valid), "of": len(neighbours), "share_better": None, "median_test": None}
    if len(valid) < 4:
        return (f"unstable: only {len(valid)} of {len(neighbours)} neighbouring settings produce "
                f"enough trades to compare"), info
    better = sum(1 for n in valid if n["train"]["total"] > cur["train"]["total"])
    info["share_better"] = round(better / len(valid), 2)
    tests = sorted(n["test"]["total"] for n in valid)
    mid = len(tests) // 2
    info["median_test"] = round(tests[mid] if len(tests) % 2 else (tests[mid - 1] + tests[mid]) / 2, 4)
    if info["share_better"] < min_share:
        return (f"a sharp peak, not a plateau: only {better} of {len(valid)} neighbouring settings "
                f"beat the live ones on the training window"), info
    if info["median_test"] < cur["test"]["total"]:
        return (f"neighbouring settings do worse than the live ones on the test window "
                f"(median {info['median_test']:+.2f}% vs {cur['test']['total']:+.2f}%)"), info
    return None, info


def pick_indicator_winner(scored: List[Dict], min_train: int) -> Optional[Dict]:
    """Highest net train-window PnL among candidates with at least min_train trades.
    Test-window numbers never enter the choice - that is what keeps it an honest check."""
    best = None
    for s in scored:
        if s["train"]["n"] < min_train:
            continue
        if best is None or round(s["train"]["total"], 9) > round(best["train"]["total"], 9):
            best = s
    return best


async def run_indicator_optimize(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 3000,
                                 progress: Optional[Callable[[int, int, str], None]] = None,
                                 workers: Optional[int] = None, trials: Optional[int] = None,
                                 fee_pct: Optional[float] = None) -> Dict:
    """Searches INDICATOR_SPACE for better indicator parameters, per (ticker, tf). PREVIEW ONLY:
    nothing is written, no setting changes - the result says what would be worth trying.

    For each pair/tf: `trials` parameter sets (the live one always among them) are backtested
    on the same fetched data, each as a trigger-table dry run; the pair's CURRENT filter set is
    replayed on every table (so a candidate is judged the way it would actually trade). The
    winner is picked on the older AUTOTUNE_TRAIN_FRACTION of the bars only, then must
      1. beat the live settings on the train window by more than the noise,
      2. confirm that on the newest bars (>= AUTOTUNE_MIN_TEST_TRADES trades, gain > noise),
      3. sit on a plateau: its one-step neighbours (also backtested) mostly beat the live set too.
    Otherwise `chosen` stays the live set and `reason` says which gate failed. With dozens of
    candidates the best train score is biased upward - gates 2 and 3 exist for that, and an
    accepted result is still a candidate to forward-test, not a guarantee.

    Returns {"fee_pct","trials","space","bar_coverage","skipped","results": {ticker: {tf: {
        "current","current_stats","best","best_stats","chosen","changed","reason",
        "plateau","n_trials","n_failed","top"}}}, "applied": False}"""
    import zlib
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else fee_pct
    n_trials = max(8, min(400, int(trials if trials else _cfg.INDOPT_TRIALS)))
    burn_in = _cfg.INDOPT_BURN_IN_BARS
    counters = {"done": 0, "total": 0}
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []
    off = {k: False for k in FILTER_KEYS}

    def _tick(label: str):
        def cb(_fut):
            counters["done"] += 1
            _report_progress(progress, counters["done"], counters["total"], label)
        return cb

    def _triggers(outcome) -> List[Dict]:
        _count, history, _bars = outcome
        return (history.pop("__stats__", None) or {}).get("trades", [])

    async def optimize_one(pool: SimPool, t: str, f: str, inputs: Dict) -> Dict:
        df = inputs["df"]
        n_bars = len(df)
        flags = current_filter_flags(t, f)
        live = indicator_params(None)
        live = {k: live[k] for k in INDICATOR_SPACE}
        first_idx, last_idx = burn_in, n_bars - _cfg.MAX_HOLD_BARS
        cutoff = first_idx + int((last_idx - first_idx) * _cfg.AUTOTUNE_TRAIN_FRACTION)

        def submit(params: Dict, label: str):
            fut = pool.submit({
                "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                "tp1_sl_fraction": None, "dry_run": True, "df": df,
                "compute_confidence": False, "benchmark_df": None, "htf_df": inputs["htf_df"],
                "filter_overrides": off, "collect_stats": True, "trigger_table": True,
                "indicator_overrides": params,
            })
            fut.add_done_callback(_tick(label))
            return fut

        cands = sample_indicator_candidates(n_trials, zlib.crc32(f"{t}|{f}".encode()), include=live)
        counters["total"] += len(cands)
        outs = await asyncio.gather(*(submit(c, f"{t} {f}") for c in cands), return_exceptions=True)

        scored: List[Dict] = []
        failed = 0
        for params, out in zip(cands, outs):
            if isinstance(out, BaseException):
                failed += 1
                logger.error(f"run_indicator_optimize: {t} {f} {params}: {out!r}")
                continue
            scored.append(score_indicator_candidate(params, _triggers(out), flags, f, cutoff, burn_in, fee))
        cur = next((s for s in scored if s["params"] == live), None)
        if cur is None:
            raise RuntimeError("the live-settings backtest itself failed, nothing to compare against")

        res: Dict = {
            "current": live, "current_stats": {k: cur[k] for k in ("train", "test", "all")},
            "best": None, "best_stats": None, "chosen": dict(live), "changed": False, "reason": "",
            "plateau": None, "n_trials": len(scored), "n_failed": failed,
            "top": [_public_score(s) for s in sorted(
                (s for s in scored if s["train"]["n"] >= _cfg.AUTOTUNE_MIN_TRAIN_TRADES),
                key=lambda s: -s["train"]["total"])[:5]],
        }
        win = pick_indicator_winner(scored, _cfg.AUTOTUNE_MIN_TRAIN_TRADES)
        if win is None:
            res["reason"] = f"no candidate reaches {_cfg.AUTOTUNE_MIN_TRAIN_TRADES} trades in the training window"
            return res
        res["best"] = win["params"]
        res["best_stats"] = {k: win[k] for k in ("train", "test", "all")}
        if win is cur:
            res["reason"] = f"the live settings are already the best of the {len(scored)} tried"
            return res
        why = judge_indicator_winner(cur, win, fee, _cfg.AUTOTUNE_MIN_TEST_TRADES,
                                     _cfg.AUTOTUNE_MIN_GAIN_SE, _cfg.AUTOTUNE_MIN_TEST_GAIN_SE)
        if why is not None:
            res["reason"] = why
            return res

        # plateau check - only now, so a rejected pair costs no extra backtests
        known = {tuple(s["params"][k] for k in INDICATOR_SPACE) for s in scored}
        neigh = [p for p in indicator_neighbours(win["params"])]
        fresh = [p for p in neigh if tuple(p[k] for k in INDICATOR_SPACE) not in known]
        counters["total"] += len(fresh)
        nouts = await asyncio.gather(*(submit(p, f"{t} {f} (stability)") for p in fresh), return_exceptions=True)
        neigh_scored = [s for s in scored if s["params"] in neigh]
        for params, out in zip(fresh, nouts):
            if isinstance(out, BaseException):
                logger.error(f"run_indicator_optimize: {t} {f} neighbour {params}: {out!r}")
                continue
            neigh_scored.append(score_indicator_candidate(params, _triggers(out), flags, f, cutoff, burn_in, fee))
        why, info = judge_plateau(cur, neigh_scored, _cfg.AUTOTUNE_MIN_TRAIN_TRADES, _cfg.INDOPT_PLATEAU_SHARE)
        res["plateau"] = info
        if why is not None:
            res["reason"] = why
            return res
        res["chosen"] = dict(win["params"])
        res["changed"] = True
        res["reason"] = "better on the training window, confirmed on the test window, and stable around the optimum"
        return res

    prepared: List[tuple] = []
    _report_progress(progress, 0, 0, "starting")
    for t in tickers:
        for f in tfs:
            _report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
            try:
                inputs = await asyncio.to_thread(_prefetch_backtest_inputs, exchange, t, f, num_bars, False)
            except Exception as e:
                logger.error(f"run_indicator_optimize: fetch error for {t} {f}: {e}")
                skipped.append({"ticker": t, "tf": f, "reason": f"data fetch failed: {e}"})
                continue
            bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
            if inputs["df"] is None or len(inputs["df"]) < burn_in + _cfg.MAX_HOLD_BARS + 100:
                skipped.append({"ticker": t, "tf": f,
                                "reason": f"not enough history (got {inputs['bars_fetched']} bars)"})
                continue
            prepared.append((t, f, inputs))

    results: Dict[str, Dict] = {}
    async with SimPool(workers) as pool:
        outcomes = await asyncio.gather(*(optimize_one(pool, t, f, inp) for t, f, inp in prepared),
                                        return_exceptions=True)
    for (t, f, _inp), outcome in zip(prepared, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_indicator_optimize: {t} {f} failed: {outcome!r}")
            skipped.append({"ticker": t, "tf": f, "reason": f"optimization failed: {outcome}"})
            continue
        results.setdefault(t, {})[f] = outcome
    return {"fee_pct": fee, "trials": n_trials,
            "space": {k: {"low": lo, "high": hi, "step": st} for k, (_c, lo, hi, st) in INDICATOR_SPACE.items()},
            "bar_coverage": bar_coverage, "skipped": skipped, "results": results, "applied": False}

# =====================================================================
# 🔄  HELPER FUNCTIONS
# =====================================================================

def make_state() -> Dict:
    """Creates the initial state with independent A and U tracks."""
    return {
        "a_in_long": False,
        "a_in_short": False,
        "a_long_bar": None,
        "a_short_bar": None,
        "last_a_long_bar": None,
        "last_a_short_bar": None,
        # 🆕 FIX BUG-LO005: time-based cooldown instead of positional bar_idx
        # (see cooldown_ok in check_signals) — last_a_long_bar/last_a_short_bar
        # above are kept only for debugging/backward compatibility, the
        # cooldown no longer reads them.
        "last_a_long_time": None,
        "last_a_short_time": None,
        "last_a_long_cd_bars": None,   # cooldown length armed by the last exit (see close_trade)
        "last_a_short_cd_bars": None,
        # 🆕 Kimi review #1: at most one open_position attempt per A-track
        # per closed bar, even if it was rejected (see _safe_open_position).
        "last_a_long_attempt_bar": None,
        "last_a_short_attempt_bar": None,
        "u_in_long": False,
        "u_in_short": False,
        "u_long_bar": None,
        "u_short_bar": None,
        "last_u_long_bar": None,
        "last_u_short_bar": None,
        "last_u_long_time": None,
        "last_u_short_time": None,
        "last_u_long_cd_bars": None,
        "last_u_short_cd_bars": None,
        "last_bar_time": None,
        "last_processed_bar_time": None,
        "a_active_trade": None,
        "u_active_trade": None,
        "a_trade_history": [],
        "u_trade_history": [],
        "a_bars_in_trade": 0,
        "u_bars_in_trade": 0,
        "a_last_closure_notified": False,
        "u_last_closure_notified": False,
        "active_trade": None,
        "bars_in_trade": 0,
        "last_closure_notified": False,
    }

def _ensure_history_slot(history: Dict, ticker: str, tf: str):
    """Creates a history slot if it doesn't exist yet."""
    if ticker not in history:
        history[ticker] = {}
    if tf not in history[ticker]:
        history[ticker][tf] = {"long": [], "short": []}
