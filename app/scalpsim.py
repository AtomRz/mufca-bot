"""
scalpsim.py - does a scalping-timeframe (5m / 15m) entry logic earn money AFTER costs? (`!scalpsim`,
Lab -> "Scalping check", POST /api/scalpsim)

MEASUREMENT ONLY: nothing is applied, no setting is touched, no signal is produced for the live bot.
It exists to answer one question before any scalping tab or auto-execution is built: is there an
edge on 5m/15m that survives the exchange fee and the slippage, in the older AND the newer part of
the history, on every pair?

Why a separate engine and not the A/U tracks: those are trend / multi-timeframe signals tuned on 1h/4h.
Scalping needs its own, simple, fast logic. Three entry ideas are measured (all long/short, one
position at a time, entry at the OPEN of the bar after the signal bar):

  * vwap_pullback - trend (EMA20/EMA50), an earlier push away from the daily VWAP, then a pullback
                    that touches VWAP and closes back on the trend side with a confirming candle;
  * ema_pullback  - same idea with EMA20 as the pullback level;
  * range_break   - close beyond the previous 20-bar range with volume expansion and a real-size
                    bar, in the direction of the trend.

each combined with three exit presets (stop / target in ATR multiples, plus a time stop). If a stop and
a target are both inside one bar the STOP is assumed to hit first (pessimistic: from a 5m bar alone
we cannot know the order, so the result is never flattered).

A second family (v5.20.0) fades extremes instead of following the trend, only in a flat market
(EMA50 moved less than 1.5 ATR over the last 20 bars), with the target at the level price is expected
to revert to (the stop is still an ATR multiple, from the entry):

  * vwap_band_fade - price touches the daily VWAP -2 / +2 sigma band (volume-weighted, not in the
                     first 4 hours of the UTC day) and closes back inside with a confirming candle;
                     target = VWAP;
  * range_fade     - a sweep beyond the previous 48-bar extreme that closes back inside, in a range
                     2-6 ATR wide; target = the middle of the range;
  * rsi_band_fade  - close beyond the 20-bar Bollinger band (2.5 sigma) with RSI(5) below 15 / above 85;
                     target = the 20-bar mean.
Trades whose target is closer than 0.6 ATR are not taken (there is nothing to earn after costs).

Costs: every trade pays `fee_pct` (round trip, default the same AUTOTUNE_FEE_PCT the other simulators
use) plus `slip_pct` per side. Gross and net are both reported, because on 5m the fee is often most of
the typical move - that ratio (cost vs ATR) is printed too and is the first thing to read.

Windows: the older 60% (early) and newest 40% (late) of the bars, like every other study here. A row
"holds" only if net PnL is positive in BOTH windows with enough trades in each; the cross-pair check
keeps rows that hold on EVERY pair of the same timeframe. Many variants are tested, so a few will look
good by chance - treat a pass as a candidate for forward testing, not as proof.
"""

import asyncio
import logging
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

import config as _cfg
import signals as _sig
from utils import parse_ohlcv

logger = logging.getLogger(__name__)

SCALP_TIMEFRAMES = ("5m", "15m")
ALLOWED_TIMEFRAMES = ("1m", "5m", "15m")
DEFAULT_SLIP_PCT = 0.01          # per side, % of price
MIN_TRADES_PER_WINDOW = 20       # fewer trades than this in a window = "thin", never "holds"
WARMUP_BARS = 60
MAX_HOLD_BARS = 30               # time stop: close at the close of the 30th bar
EXIT_PRESETS: Tuple[Tuple[float, float], ...] = ((1.0, 1.5), (1.0, 1.0), (1.5, 2.5))  # (stop ATR, target ATR)
TREND_VARIANTS = ("vwap_pullback", "ema_pullback", "range_break")
REVERT_VARIANTS = ("vwap_band_fade", "range_fade", "rsi_band_fade")
REVERT_STOPS: Tuple[float, ...] = (1.0, 1.5, 2.0)   # stop in ATR multiples for the reversion family (target = the mean)
MIN_TARGET_ATR = 0.6                                 # a reversion target closer than this is skipped
FAMILIES = ("revert", "trend", "all")
DEFAULT_FAMILY = "revert"                            # the trend family was measured and did not hold (v5.19.0)


def variants_for(family: str) -> Tuple[str, ...]:
    if family not in FAMILIES:
        raise ValueError(f"unknown family {family!r} (use one of {', '.join(FAMILIES)})")
    return {"revert": REVERT_VARIANTS, "trend": TREND_VARIANTS, "all": TREND_VARIANTS + REVERT_VARIANTS}[family]


# ── parsing ───────────────────────────────────────────────────────────
def parse_timeframes(raw: Optional[str]) -> List[str]:
    """'5m,15m' -> ['5m', '15m']; None/empty -> the defaults. Raises ValueError on an unsupported timeframe."""
    if not raw:
        return list(SCALP_TIMEFRAMES)
    out: List[str] = []
    for part in str(raw).replace(";", ",").split(","):
        p = part.strip().lower()
        if not p:
            continue
        if p not in ALLOWED_TIMEFRAMES:
            raise ValueError(f"{p!r} is not a supported scalping timeframe (use one of {', '.join(ALLOWED_TIMEFRAMES)})")
        if p not in out:
            out.append(p)
    return out or list(SCALP_TIMEFRAMES)


# ── indicators ────────────────────────────────────────────────────────
def _atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    prev_close = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - prev_close).abs(), (df["low"] - prev_close).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean()


def _daily_vwap(df: pd.DataFrame) -> pd.Series:
    """VWAP anchored at 00:00 UTC of every day (cumulative typical price x volume / cumulative volume)."""
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    day = (df["timestamp"] // 86_400_000).astype("int64")
    pv = (typical * df["volume"]).groupby(day).cumsum()
    vol = df["volume"].groupby(day).cumsum()
    return pv / vol.replace(0, np.nan)


def build_features(df: pd.DataFrame) -> pd.DataFrame:
    f = pd.DataFrame(index=df.index)
    f["atr"] = _atr(df)
    f["ema_f"] = df["close"].ewm(span=20, adjust=False).mean()
    f["ema_s"] = df["close"].ewm(span=50, adjust=False).mean()
    f["vwap"] = _daily_vwap(df)
    f["vol_ma"] = df["volume"].rolling(20, min_periods=20).mean()
    # volume-weighted standard deviation around the daily VWAP: sqrt(E[p^2] - E[p]^2)
    typical = (df["high"] + df["low"] + df["close"]) / 3.0
    day = (df["timestamp"] // 86_400_000).astype("int64")
    pv2 = (typical * typical * df["volume"]).groupby(day).cumsum()
    vol = df["volume"].groupby(day).cumsum().replace(0, np.nan)
    f["vwap_sd"] = np.sqrt(((pv2 / vol) - f["vwap"] ** 2).clip(lower=0))
    f["day_ms"] = df["timestamp"] % 86_400_000
    f["bb_mid"] = df["close"].rolling(20, min_periods=20).mean()
    f["bb_sd"] = df["close"].rolling(20, min_periods=20).std(ddof=0)
    d = df["close"].diff()
    up_avg = d.clip(lower=0).ewm(alpha=1.0 / 5, adjust=False, min_periods=5).mean()
    dn_avg = (-d.clip(upper=0)).ewm(alpha=1.0 / 5, adjust=False, min_periods=5).mean()
    f["rsi5"] = 100.0 - 100.0 / (1.0 + up_avg / dn_avg.replace(0, np.nan))
    f["flat"] = (f["ema_s"] - f["ema_s"].shift(20)).abs() < 1.5 * f["atr"]
    return f


# ── entry signals (evaluated on bar i's close, the trade enters at bar i+1's open) ──
def entry_signals(df: pd.DataFrame, f: pd.DataFrame, variant: str) -> Tuple[np.ndarray, np.ndarray, Optional[np.ndarray]]:
    """(long, short, level): boolean arrays aligned with df, and - for the reversion family - the price level
    the trade targets (None for the trend family, whose target is an ATR multiple)."""
    o, h, l, c = df["open"], df["high"], df["low"], df["close"]
    atr, ema_f, ema_s, vwap = f["atr"], f["ema_f"], f["ema_s"], f["vwap"]
    up = (ema_f > ema_s) & (c > ema_s) & (ema_s > ema_s.shift(5))
    down = (ema_f < ema_s) & (c < ema_s) & (ema_s < ema_s.shift(5))
    bull, bear = c > o, c < o

    if variant == "vwap_pullback":
        # an earlier push away from VWAP (not counting the signal bar), then a touch of VWAP and a rejection
        pushed_up = (h - vwap).shift(1).rolling(12).max() >= atr
        pushed_down = (vwap - l).shift(1).rolling(12).max() >= atr
        long_ = up & pushed_up & (l <= vwap + 0.1 * atr) & (c > vwap) & bull
        short = down & pushed_down & (h >= vwap - 0.1 * atr) & (c < vwap) & bear
    elif variant == "ema_pullback":
        pushed_up = (h - ema_f).shift(1).rolling(10).max() >= 0.8 * atr
        pushed_down = (ema_f - l).shift(1).rolling(10).max() >= 0.8 * atr
        long_ = up & pushed_up & (l <= ema_f) & (c > ema_f) & bull
        short = down & pushed_down & (h >= ema_f) & (c < ema_f) & bear
    elif variant == "range_break":
        hi20 = h.rolling(20).max().shift(1)
        lo20 = l.rolling(20).min().shift(1)
        vol_ok = df["volume"] > 1.5 * f["vol_ma"]
        size_ok = (h - l) >= 0.8 * atr
        long_ = up & (c > hi20) & vol_ok & size_ok & bull
        short = down & (c < lo20) & vol_ok & size_ok & bear
    elif variant in REVERT_VARIANTS:
        flat = f["flat"]
        if variant == "vwap_band_fade":
            sd = f["vwap_sd"]
            lo_band, hi_band = vwap - 2.0 * sd, vwap + 2.0 * sd
            late = f["day_ms"] >= 4 * 3_600_000
            level = vwap
            long_ = flat & late & (l <= lo_band) & (c > lo_band) & bull
            short = flat & late & (h >= hi_band) & (c < hi_band) & bear
        elif variant == "range_fade":
            hi48 = h.rolling(48).max().shift(1)
            lo48 = l.rolling(48).min().shift(1)
            wide = (hi48 - lo48)
            ranged = (wide >= 2 * atr) & (wide <= 6 * atr)
            level = (hi48 + lo48) / 2.0
            long_ = flat & ranged & (l < lo48) & (c > lo48) & bull
            short = flat & ranged & (h > hi48) & (c < hi48) & bear
        else:  # rsi_band_fade
            lo_band = f["bb_mid"] - 2.5 * f["bb_sd"]
            hi_band = f["bb_mid"] + 2.5 * f["bb_sd"]
            level = f["bb_mid"]
            long_ = flat & (c < lo_band) & (f["rsi5"] < 15)
            short = flat & (c > hi_band) & (f["rsi5"] > 85)
        # nothing to earn when the mean is too close
        long_ = long_ & ((level - c) >= MIN_TARGET_ATR * atr)
        short = short & ((c - level) >= MIN_TARGET_ATR * atr)
        return long_.fillna(False).to_numpy(), short.fillna(False).to_numpy(), level.to_numpy(float)
    else:
        raise ValueError(f"unknown variant {variant!r}")
    return long_.fillna(False).to_numpy(), short.fillna(False).to_numpy(), None


# ── trade simulation ──────────────────────────────────────────────────
def simulate(df: pd.DataFrame, f: pd.DataFrame, long_sig: np.ndarray, short_sig: np.ndarray,
             sl_atr: float, tp_atr: Optional[float], max_hold: int = MAX_HOLD_BARS,
             level: Optional[np.ndarray] = None) -> List[Dict]:
    """With `level` (reversion family) the target is level[signal bar], tp_atr is ignored. One position at a time. Returns [{"idx", "side", "exit", "bars", "gross_pct"}] where idx is the
    entry bar. Costs are NOT included (see net_pnls). Stop wins a bar in which both levels are inside."""
    o = df["open"].to_numpy(float)
    h = df["high"].to_numpy(float)
    l = df["low"].to_numpy(float)
    c = df["close"].to_numpy(float)
    atr = f["atr"].to_numpy(float)
    n = len(df)
    trades: List[Dict] = []
    i = WARMUP_BARS
    while i < n - 2:
        side = 1 if long_sig[i] else (-1 if short_sig[i] else 0)
        if side == 0 or not np.isfinite(atr[i]) or atr[i] <= 0:
            i += 1
            continue
        entry_i = i + 1
        entry = o[entry_i]
        risk = sl_atr * atr[i]
        sl = entry - side * risk
        tp = entry + side * tp_atr * atr[i] if level is None else level[i]
        if not np.isfinite(tp) or side * (tp - entry) <= 0:
            i += 1  # the open already ran past the target: nothing left to trade
            continue
        exit_px, exit_type, j = c[min(entry_i + max_hold - 1, n - 1)], "time", min(entry_i + max_hold - 1, n - 1)
        for k in range(entry_i, min(entry_i + max_hold, n)):
            hit_sl = l[k] <= sl if side == 1 else h[k] >= sl
            hit_tp = h[k] >= tp if side == 1 else l[k] <= tp
            if hit_sl:
                exit_px, exit_type, j = sl, "sl", k
                break
            if hit_tp:
                exit_px, exit_type, j = tp, "tp", k
                break
        trades.append({"idx": entry_i, "side": "long" if side == 1 else "short", "exit": exit_type,
                       "bars": j - entry_i + 1, "gross_pct": side * (exit_px - entry) / entry * 100.0})
        i = j + 1  # next signal can be taken only after this trade is closed
    return trades


def net_pnls(trades: List[Dict], cost_pct: float) -> List[float]:
    return [t["gross_pct"] - cost_pct for t in trades]


def window_stats(trades: List[Dict], cost_pct: float) -> Dict:
    n = len(trades)
    if n == 0:
        return {"n": 0, "win_rate": 0.0, "avg": 0.0, "gross_avg": 0.0, "total": 0.0, "tp": 0, "sl": 0, "time": 0}
    nets = net_pnls(trades, cost_pct)
    return {
        "n": n,
        "win_rate": round(sum(1 for x in nets if x > 0) / n, 4),
        "avg": round(float(np.mean(nets)), 4),
        "gross_avg": round(float(np.mean([t["gross_pct"] for t in trades])), 4),
        "total": round(float(np.sum(nets)), 4),
        "tp": sum(1 for t in trades if t["exit"] == "tp"),
        "sl": sum(1 for t in trades if t["exit"] == "sl"),
        "time": sum(1 for t in trades if t["exit"] == "time"),
    }


def verdict(early: Dict, late: Dict) -> str:
    if early["n"] < MIN_TRADES_PER_WINDOW or late["n"] < MIN_TRADES_PER_WINDOW:
        return "thin"
    if early["total"] > 0 and late["total"] > 0:
        return "holds"
    if early["total"] <= 0 and late["total"] <= 0:
        return "fails"
    return "mixed"


def analyse_pair(df: pd.DataFrame, cost_pct: float, train_fraction: float, family: str = DEFAULT_FAMILY) -> Dict:
    """All variant x exit-preset rows for one pair/timeframe. Pure function of its arguments."""
    f = build_features(df)
    n = len(df)
    first_idx, last_idx = WARMUP_BARS, n - 1
    cutoff = first_idx + int((last_idx - first_idx) * train_fraction)
    atr_pct = float((f["atr"] / df["close"] * 100.0).iloc[WARMUP_BARS:].median())
    rows: List[Dict] = []
    for variant in variants_for(family):
        long_sig, short_sig, level = entry_signals(df, f, variant)
        presets = EXIT_PRESETS if level is None else tuple((sl, None) for sl in REVERT_STOPS)
        for sl_atr, tp_atr in presets:
            trades = simulate(df, f, long_sig, short_sig, sl_atr, tp_atr, level=level)
            early = [t for t in trades if t["idx"] < cutoff]
            late = [t for t in trades if t["idx"] >= cutoff]
            es, ls = window_stats(early, cost_pct), window_stats(late, cost_pct)
            rows.append({
                "variant": variant, "sl_atr": sl_atr, "tp_atr": tp_atr,
                "total": window_stats(trades, cost_pct), "early": es, "late": ls,
                "long_avg": round(float(np.mean(net_pnls([t for t in trades if t["side"] == "long"], cost_pct))), 4)
                if any(t["side"] == "long" for t in trades) else None,
                "short_avg": round(float(np.mean(net_pnls([t for t in trades if t["side"] == "short"], cost_pct))), 4)
                if any(t["side"] == "short" for t in trades) else None,
                "verdict": verdict(es, ls),
            })
    return {"bars": n, "atr_pct": round(atr_pct, 4), "cost_pct": round(cost_pct, 4),
            "cost_to_atr": round(cost_pct / atr_pct, 2) if atr_pct > 0 else None, "rows": rows}


def cross_consistency(results: Dict[str, Dict[str, Dict]]) -> List[Dict]:
    """Rows that 'hold' on EVERY pair of one timeframe (needs 2+ pairs on that timeframe)."""
    by_key: Dict[Tuple[str, str, float, Optional[float]], Dict[str, str]] = {}
    for ticker, per_tf in results.items():
        for tf, r in per_tf.items():
            for row in r["rows"]:
                by_key.setdefault((tf, row["variant"], row["sl_atr"], row["tp_atr"]), {})[ticker] = row["verdict"]
    out: List[Dict] = []
    for (tf, variant, sl_atr, tp_atr), per_pair in by_key.items():
        if len(per_pair) >= 2 and all(v == "holds" for v in per_pair.values()):
            out.append({"tf": tf, "variant": variant, "sl_atr": sl_atr, "tp_atr": tp_atr, "pairs": sorted(per_pair)})
    return out


# ── the run (Discord + web share it) ──────────────────────────────────
async def run_scalpsim(exchange, tickers: List[str], tfs: List[str], num_bars: int = 9900,
                       progress: Optional[Callable[[int, int, str], None]] = None,
                       fee_pct: Optional[float] = None, slip_pct: Optional[float] = None,
                       family: str = DEFAULT_FAMILY) -> Dict:
    """Dry run, measurement only. Returns {"fee_pct","slip_pct","cost_pct","train_fraction","family","bar_coverage",
    "skipped","results": {ticker: {tf: analyse_pair(...)}}, "consistent": [...]}."""
    variants_for(family)  # validates the name early
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else float(fee_pct)
    slip = DEFAULT_SLIP_PCT if slip_pct is None else float(slip_pct)
    cost = fee + 2.0 * slip
    train = _cfg.AUTOTUNE_TRAIN_FRACTION
    total = len(tickers) * len(tfs)
    done = 0
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []
    results: Dict[str, Dict[str, Dict]] = {}
    _sig._report_progress(progress, 0, total, "starting")
    for t in tickers:
        for tf in tfs:
            _sig._report_progress(progress, done, total, f"fetching {t} {tf}")
            try:
                bars = await asyncio.to_thread(_sig._fetch_ohlcv_paginated, exchange, t, tf, num_bars + 1)
            except Exception as e:
                logger.error(f"run_scalpsim: fetch error for {t} {tf}: {e}")
                skipped.append({"ticker": t, "tf": tf, "reason": f"data fetch failed: {e}"})
                done += 1
                continue
            bars = (bars or [])[:-1]  # the newest bar is still forming
            bar_coverage.append({"ticker": t, "tf": tf, "requested": num_bars, "got": len(bars)})
            if len(bars) < 600:
                skipped.append({"ticker": t, "tf": tf, "reason": f"not enough history (got {len(bars)} bars)"})
                done += 1
                continue
            df = parse_ohlcv(bars).dropna().reset_index(drop=True)
            try:
                r = await asyncio.to_thread(analyse_pair, df, cost, train, family)
            except Exception as e:
                logger.error(f"run_scalpsim: analysis error for {t} {tf}: {e}", exc_info=True)
                skipped.append({"ticker": t, "tf": tf, "reason": f"analysis failed: {e}"})
                done += 1
                continue
            results.setdefault(t, {})[tf] = r
            done += 1
            _sig._report_progress(progress, done, total, f"finished {t} {tf}")
    return {"fee_pct": fee, "slip_pct": slip, "cost_pct": round(cost, 4), "train_fraction": train, "family": family,
            "bar_coverage": bar_coverage, "skipped": skipped, "results": results,
            "consistent": cross_consistency(results)}
