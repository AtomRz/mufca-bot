"""
trailsim.py - would a trailing stop on the second half of the position beat the fixed TP2? (`!trailsim`,
Lab -> "Trailing stop", POST /api/trailsim)

Today after TP1 the bot banks half, moves the stop to entry + TP1_SL_FRACTION x TP1 and waits for the fixed
TP2 (or the stop, or the end of MAX_HOLD_BARS). Trades that reach TP1 often run well past TP2, so the
question is whether letting the remainder run behind a trailing stop earns more. MEASUREMENT ONLY: nothing
is applied, no setting is touched, no history is written.

Method (the same bar-by-bar rules as the backtest / autopsy replay):
  * one trigger-table backtest per pair / timeframe with all filters off, plus the per-bar series;
  * the pair's CURRENT filter set decides which triggers count as "taken" (signals.replay_filter_set) - these
    carry the verdict; ALL raw triggers are replayed too as a robustness check (more trades, same rules);
  * every taken trade is re-played with each trailing variant. After TP1 the stop of the remainder is
    max(entry + TP1_SL_FRACTION x TP1, best favourable excursion of the PREVIOUS bars - m x ATR(entry bar)),
    checked against the next bar first (a bar that touches both the stop and a new high exits at the stop);
    the remainder that is still open at the end of the horizon closes at that bar's close;
  * the trailing stop has to be amended on the exchange after every bar, so its fills get a slippage
    charge (slip_pct, default 0.03% of price on the remainder); the live fixed stop gets none;
  * the baseline replay is checked against what the backtest recorded (check.mismatch > 0 => do not trust).

Second study, the exit grid (`grid` in the result): the same trades replayed with a farther fixed TP2
(multiples of TP1) and a higher stop after TP1 (fraction of the way to TP1), no trailing. Every cell is
compared with the current exits replayed under the same slippage rule; a stop fill after TP1 is charged
slip_pct, and a TP1 bar that closes beyond the moved stop counts as stopped (the stop was crossed after TP1).
A cell "helps" only if it earns more in BOTH windows AND still has a gain once the five best trades are removed.

A variant "helps" a pair/timeframe only if it earns more than the current exits in BOTH the older 60% and the
newest 40% of the history; the cross-pair check keeps the ones that help EVERY pair of one timeframe. The
share of the gain that comes from the five best trades is shown too: a gain made of a handful of runners
is not a rule.
"""

import asyncio
import logging
import math
from typing import Callable, Dict, List, Optional, Tuple

import ccxt

import config as _cfg
from sim_pool import SimPool
import signals as _sig

logger = logging.getLogger(__name__)

FILTER_KEYS = _sig.FILTER_KEYS
DEFAULT_SLIP_PCT = 0.03

# name -> replay options. trail_m = ATR multiple of the trail, tp2 = keep the fixed TP2 as well, hold = bars.
VARIANTS: List[Dict] = [
    {"name": "trail 1.5xATR, no TP2", "trail_m": 1.5, "tp2": False, "hold": None},
    {"name": "trail 2xATR, no TP2", "trail_m": 2.0, "tp2": False, "hold": None},
    {"name": "trail 3xATR, no TP2", "trail_m": 3.0, "tp2": False, "hold": None},
    {"name": "trail 2xATR + TP2", "trail_m": 2.0, "tp2": True, "hold": None},
    {"name": "trail 3xATR + TP2", "trail_m": 3.0, "tp2": True, "hold": None},
    {"name": "trail 2xATR, no TP2, hold 40", "trail_m": 2.0, "tp2": False, "hold": 40},
    {"name": "trail 3xATR, no TP2, hold 40", "trail_m": 3.0, "tp2": False, "hold": 40},
]


def replay_trail(S: Dict, t: Dict, trail_m: Optional[float], tp2_cap: bool, hold: int, tp1_frac: float,
                 slip_pct: float = 0.0, tp1_first: bool = True) -> Optional[Tuple[float, str]]:
    """One trade bar by bar, % of entry. Half of the position closes at TP1, the other half ends at X:
    pnl = (TP1 + X) / 2. trail_m=None and tp2_cap=True is the live rule (it must reproduce the backtest).
    Returns (pnl, exit_type) or None when the bars are not there."""
    i = int(t["idx"])
    n = len(S["close"])
    entry = float(S["close"][i])
    if entry <= 0 or i + 1 >= n:
        return None
    long_ = t["side"] == "long"
    sl, tp1, tp2 = float(t["sl_pct"]), float(t["tp1_pct"]), float(t["tp2_pct"])
    atrp = float(S["atr"][i]) / entry * 100
    cur = sl
    reached = False
    best = 0.0  # best favourable excursion of the previous bars (after TP1)
    last = min(i + hold, n - 1)
    for j in range(i + 1, last + 1):
        h, l = float(S["high"][j]), float(S["low"][j])
        fav = ((h - entry) if long_ else (entry - l)) / entry * 100
        adv = ((entry - l) if long_ else (h - entry)) / entry * 100
        if not reached:
            if fav >= tp1 and fav < tp2 and adv >= cur:  # TP1 and the stop in one bar
                if tp1_first:
                    return (tp1 + tp1_frac * tp1) / 2, "sl_after_tp1"
                return -cur, "sl"
            if adv >= cur:
                return -cur, "sl"
            if fav >= tp2 and tp2_cap:
                return (tp1 + tp2) / 2, "tp"
            if fav >= tp1:
                reached = True
                best = fav
                continue
        else:
            stop = tp1_frac * tp1
            if trail_m is not None:
                stop = max(stop, best - trail_m * atrp)
            if adv >= -stop:
                x = stop - (slip_pct if trail_m is not None else 0.0)
                return (tp1 + x) / 2, "sl_after_tp1"
            if tp2_cap and fav >= tp2:
                return (tp1 + tp2) / 2, "tp"
            best = max(best, fav)
    c = ((float(S["close"][last]) - entry) if long_ else (entry - float(S["close"][last]))) / entry * 100
    return ((tp1 + c) / 2 if reached else c), "cancelled"


def _deltas(S: Dict, trades: List[Dict], var: Dict, fee: float, slip: float, tp1_frac: float,
            cutoff: int) -> Dict:
    """Variant vs the recorded (live) exits over the same trades. Pure function of its arguments."""
    hold = var["hold"] or _cfg.MAX_HOLD_BARS
    n = len(S["close"])
    rows: List[Tuple[int, float, float]] = []  # (idx, base net, variant net)
    for t in trades:
        if not (t.get("sl_pct") and t.get("tp1_pct") and t.get("tp2_pct")):
            continue
        i = int(t["idx"])
        if i + hold > n - 1:  # a longer horizon needs bars the history does not have
            continue
        r = replay_trail(S, t, var["trail_m"], var["tp2"], hold, tp1_frac, slip)
        if r is None:
            continue
        rows.append((i, float(t["moved_pct"]) - fee, r[0] - fee))
    d = [new - base for _i, base, new in rows]
    cnt = len(d)
    gain = sum(d)
    mean = gain / cnt if cnt else 0.0
    sd = math.sqrt(sum((x - mean) ** 2 for x in d) / (cnt - 1)) if cnt > 1 else 0.0
    z = mean / (sd / math.sqrt(cnt)) if sd > 0 else None
    changed = [x for x in d if abs(x) > 1e-9]
    top5 = sum(sorted((x for x in d if x > 0), reverse=True)[:5])
    d_early = sum(new - base for i, base, new in rows if i < cutoff)
    d_late = sum(new - base for i, base, new in rows if i >= cutoff)
    if d_early > 0 and d_late > 0:
        verdict = "helps"
    elif d_early < 0 and d_late < 0:
        verdict = "hurts"
    else:
        verdict = "mixed"

    def side(sel):
        pn = [(b, nw) for i, b, nw in rows if sel(i)]
        return {"n": len(pn), "base": round(sum(b for b, _ in pn), 4), "new": round(sum(nw for _, nw in pn), 4)}

    return {
        "name": var["name"], "n": cnt,
        "total": side(lambda i: True), "early": side(lambda i: i < cutoff), "late": side(lambda i: i >= cutoff),
        "gain": round(gain, 4), "avg": round(mean, 4), "z": round(z, 2) if z is not None else None,
        "changed": len(changed), "better": sum(1 for x in changed if x > 0), "worse": sum(1 for x in changed if x < 0),
        "top5_share": round(top5 / gain, 2) if gain > 0 else None,
        "gain_without_top5": round(gain - top5, 4),
        "d_early": round(d_early, 4), "d_late": round(d_late, 4), "verdict": verdict,
    }


def analyze_pair(S: Dict, triggers: List[Dict], taken: List[Dict], fee: float, slip: float, cutoff: int,
                 tp1_frac: float, variants: Optional[List[Dict]] = None) -> Dict:
    """Taken trades carry the verdict, all raw triggers are the robustness check."""
    variants = variants or VARIANTS
    usable = [t for t in taken if t.get("sl_pct") and t.get("tp1_pct") and t.get("tp2_pct")]
    mism = 0
    for t in usable:
        r = replay_trail(S, t, None, True, _cfg.MAX_HOLD_BARS, tp1_frac)
        if r is None or abs(r[0] - float(t["moved_pct"])) > 0.01 or (
                r[1] != ("sl" if t["exit_type"] == "sl" else t["exit_type"])):
            mism += 1
    base_net = [float(t["moved_pct"]) - fee for t in usable]
    return {
        "check": {"replayed": len(usable), "mismatch": mism},
        "baseline": {"n": len(base_net), "total": round(sum(base_net), 4),
                     "avg": round(sum(base_net) / len(base_net), 4) if base_net else 0.0},
        "taken": [_deltas(S, taken, v, fee, slip, tp1_frac, cutoff) for v in variants],
        "all": [_deltas(S, triggers, v, fee, slip, tp1_frac, cutoff) for v in variants],
        "n_taken": len(taken), "n_all": len(triggers),
    }


GRID_TP2 = (None, 2.0, 2.5, 3.0, 4.0)  # TP2 as a multiple of TP1; None = the trade's own (current) TP2
GRID_FRACS = (0.75, 0.9)               # stop after TP1 as a fraction of the way to TP1, besides the live one


def replay_grid(S: Dict, t: Dict, k2: Optional[float], frac: float, hold: int, slip_pct: float = 0.0,
                close_check: bool = True) -> Optional[float]:
    """Fixed-TP2 replay, % of entry: half closes at TP1, the other half at TP2 / the moved stop / the horizon.
    k2=None keeps the trade's own TP2. close_check: the TP1 bar closing beyond the moved stop means the stop was
    crossed after TP1 was touched, so it is taken. Returns pnl or None when the bars are not there."""
    i = int(t["idx"])
    n = len(S["close"])
    entry = float(S["close"][i])
    if entry <= 0 or i + 1 >= n:
        return None
    long_ = t["side"] == "long"
    sl, tp1 = float(t["sl_pct"]), float(t["tp1_pct"])
    tp2 = float(t["tp2_pct"]) if k2 is None else k2 * tp1
    stop_win = (tp1 + frac * tp1 - slip_pct) / 2
    reached = False
    last = min(i + hold, n - 1)
    for j in range(i + 1, last + 1):
        h, l = float(S["high"][j]), float(S["low"][j])
        fav = ((h - entry) if long_ else (entry - l)) / entry * 100
        adv = ((entry - l) if long_ else (h - entry)) / entry * 100
        if not reached:
            if fav >= tp1 and fav < tp2 and adv >= sl:
                return stop_win
            if adv >= sl:
                return -sl
            if fav >= tp2:
                return (tp1 + tp2) / 2
            if fav >= tp1:
                reached = True
                if close_check:
                    c = float(S["close"][j])
                    cf = ((c - entry) if long_ else (entry - c)) / entry * 100
                    if cf < frac * tp1:
                        return stop_win
        else:
            if adv >= -frac * tp1:
                return stop_win
            if fav >= tp2:
                return (tp1 + tp2) / 2
    c = float(S["close"][last])
    rem = ((c - entry) if long_ else (entry - c)) / entry * 100
    return (tp1 + rem) / 2 if reached else rem


def _grid_cell(S: Dict, trades: List[Dict], k2: Optional[float], frac: float, base_frac: float, slip: float,
               cutoff: int, n_bars: int) -> Dict:
    hold = _cfg.MAX_HOLD_BARS
    rows: List[Tuple[int, float]] = []  # (idx, variant - current under the same slip rule)
    for t in trades:
        if not (t.get("sl_pct") and t.get("tp1_pct") and t.get("tp2_pct")):
            continue
        a = replay_grid(S, t, k2, frac, hold, slip)
        b = replay_grid(S, t, None, base_frac, hold, slip)
        if a is None or b is None:
            continue
        rows.append((int(t["idx"]), a - b))
    d = [x for _i, x in rows]
    cnt = len(d)
    gain = sum(d)
    mean = gain / cnt if cnt else 0.0
    sd = math.sqrt(sum((x - mean) ** 2 for x in d) / (cnt - 1)) if cnt > 1 else 0.0
    top5 = sum(sorted((x for x in d if x > 0), reverse=True)[:5])
    d_early = sum(x for i, x in rows if i < cutoff)
    d_late = sum(x for i, x in rows if i >= cutoff)
    quarters = [0.0, 0.0, 0.0, 0.0]
    for i, x in rows:
        quarters[min(3, int(i / max(1, n_bars) * 4))] += x
    wo_top5 = gain - top5
    if d_early > 0 and d_late > 0 and wo_top5 > 0:
        verdict = "helps"
    elif d_early < 0 and d_late < 0:
        verdict = "hurts"
    else:
        verdict = "mixed"
    return {
        "tp2": k2, "frac": frac, "is_current": k2 is None and abs(frac - base_frac) < 1e-9, "n": cnt,
        "gain": round(gain, 4), "z": round(mean / (sd / math.sqrt(cnt)), 2) if sd > 0 else None,
        "d_early": round(d_early, 4), "d_late": round(d_late, 4),
        "top5_share": round(top5 / gain, 2) if gain > 0 else None, "gain_without_top5": round(wo_top5, 4),
        "quarters": [round(q, 4) for q in quarters], "verdict": verdict,
    }


def analyze_grid(S: Dict, triggers: List[Dict], taken: List[Dict], slip: float, cutoff: int, tp1_frac: float,
                 n_bars: int) -> Dict:
    fracs = sorted({round(tp1_frac, 4)} | set(GRID_FRACS))
    cells = [(k2, f) for k2 in GRID_TP2 for f in fracs]
    return {
        "tp2_values": list(GRID_TP2), "fracs": fracs, "live_frac": tp1_frac,
        "taken": [_grid_cell(S, taken, k2, f, tp1_frac, slip, cutoff, n_bars) for k2, f in cells],
        "all": [_grid_cell(S, triggers, k2, f, tp1_frac, slip, cutoff, n_bars) for k2, f in cells],
    }


def grid_consistency(results: Dict[str, Dict[str, Dict]]) -> List[Dict]:
    """Grid cells that 'help' on EVERY pair of one timeframe (taken trades; needs 2+ pairs on that timeframe)."""
    by_tf: Dict[str, Dict[Tuple, Dict[str, str]]] = {}
    for ticker, per_tf in results.items():
        for tf, r in per_tf.items():
            for c in r["grid"]["taken"]:
                if not c["is_current"]:
                    by_tf.setdefault(tf, {}).setdefault((c["tp2"], c["frac"]), {})[ticker] = c["verdict"]
    out: List[Dict] = []
    for tf, cells in by_tf.items():
        for (k2, frac), per_pair in cells.items():
            if len(per_pair) >= 2 and all(v == "helps" for v in per_pair.values()):
                out.append({"tf": tf, "tp2": k2, "frac": frac, "pairs": sorted(per_pair)})
    return out


def cross_consistency(results: Dict[str, Dict[str, Dict]]) -> List[Dict]:
    """Variants that 'help' on EVERY pair of one timeframe (taken trades; needs 2+ pairs on that timeframe)."""
    by_tf: Dict[str, Dict[str, Dict[str, str]]] = {}
    for ticker, per_tf in results.items():
        for tf, r in per_tf.items():
            for row in r["taken"]:
                by_tf.setdefault(tf, {}).setdefault(row["name"], {})[ticker] = row["verdict"]
    out: List[Dict] = []
    for tf, names in by_tf.items():
        for name, per_pair in names.items():
            if len(per_pair) >= 2 and all(v == "helps" for v in per_pair.values()):
                out.append({"tf": tf, "variant": name, "pairs": sorted(per_pair)})
    return out


async def run_trailsim(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 9900,
                       progress: Optional[Callable[[int, int, str], None]] = None,
                       workers: Optional[int] = None, fee_pct: Optional[float] = None,
                       slip_pct: Optional[float] = None) -> Dict:
    """Dry run. Returns {"fee_pct","slip_pct","train_fraction","tp1_frac","max_hold","bar_coverage","skipped",
    "results": {ticker: {tf: analyze_pair(...) + {"bars"}}}, "consistent": [...]}."""
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else fee_pct
    slip = DEFAULT_SLIP_PCT if slip_pct is None else slip_pct
    tp1_frac = _cfg.TP1_SL_FRACTION
    counters = {"done": 0, "total": len(tickers) * len(tfs)}
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []
    submitted: List[tuple] = []  # (ticker, tf, n_bars, future)
    off = {k: False for k in FILTER_KEYS}

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _sig._report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    _sig._report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                _sig._report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
                try:
                    inputs = await asyncio.to_thread(_sig._prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                except Exception as e:
                    logger.error(f"run_trailsim: fetch error for {t} {f}: {e}")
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
            logger.error(f"run_trailsim: backtest error for {t} {f}: {outcome!r}")
            skipped.append({"ticker": t, "tf": f, "reason": f"backtest failed: {outcome!r}"})
            continue
        _count, history, _bars = outcome
        stats = history.pop("__stats__", None) or {}
        series = stats.get("series")
        triggers = stats.get("trades", [])
        if not series:
            skipped.append({"ticker": t, "tf": f, "reason": "backtest returned no indicator series"})
            continue
        first_idx, last_idx = 50, n_bars - _cfg.MAX_HOLD_BARS
        if last_idx - first_idx < 200:
            skipped.append({"ticker": t, "tf": f, "reason": f"not enough history (got {n_bars} bars)"})
            continue
        cutoff = first_idx + int((last_idx - first_idx) * _cfg.AUTOTUNE_TRAIN_FRACTION)
        taken = _sig.replay_filter_set(triggers, _sig.current_filter_flags(t, f), f)
        try:
            r = await asyncio.to_thread(analyze_pair, series, triggers, taken, fee, slip, cutoff, tp1_frac)
            r["grid"] = await asyncio.to_thread(analyze_grid, series, triggers, taken, slip, cutoff, tp1_frac, n_bars)
        except Exception as e:
            logger.error(f"run_trailsim: analysis error for {t} {f}: {e}", exc_info=True)
            skipped.append({"ticker": t, "tf": f, "reason": f"analysis failed: {e}"})
            continue
        r["bars"] = n_bars
        results.setdefault(t, {})[f] = r

    return {"fee_pct": fee, "slip_pct": slip, "train_fraction": _cfg.AUTOTUNE_TRAIN_FRACTION,
            "tp1_frac": tp1_frac, "max_hold": _cfg.MAX_HOLD_BARS,
            "bar_coverage": bar_coverage, "skipped": skipped, "results": results,
            "consistent": cross_consistency(results), "grid_consistent": grid_consistency(results)}
