"""
confsim.py - would confirming a signal on the live bar before entering beat entering at the bar's close?
(`!confsim`, Lab -> "Entry confirmation", POST /api/confsim)

A signal is detected on the CLOSE of the signal bar and the bot enters at once, at that close. The idea tested
here: wait `delay` (1m / 5m / 15m), look at what the live bar did in the meantime and only then enter - at the
price of THAT moment, with the same absolute SL / TP1 / TP2. MEASUREMENT ONLY: nothing is applied, no setting
is touched, no history is written.

Method:
  * one trigger-table backtest per pair / timeframe with all filters off; the pair's CURRENT filter set decides
    which triggers are "taken" (signals.replay_filter_set) - the trades the bot would have taken;
  * every taken trade is replayed on the stored 1m / 5m / 15m candles of candles.db with the bot's exit rules
    (the stop wins a candle that also holds TP2, TP1 first when TP1 and the stop share a candle, the stop moves to
    entry + TP1_SL_FRACTION x (TP1 - entry) after TP1, the position is closed after MAX_HOLD_BARS signal bars):
    once entering at the signal close (the baseline) and once entering at the close of the first `delay` candle,
    which is known only after the wait - the decision never looks further ahead than the entry itself;
  * the variants differ only in WHICH trades they enter: "skip if the live bar broke the SL" (the live entry guard,
    only later), "skip if price already drifted against the entry by 0.25 / 0.5 of the stop distance", and "enter
    only if price is not against the entry / in its favour by 0.10 / 0.25 of the stop distance". A skipped trade
    earns nothing and pays no fee; an entered one pays the fee and the worse (or better) entry price;
  * effect = variant net PnL - baseline net PnL over the same trades, split into what the filter removed and what
    the later entry price cost. Trades are pooled over pairs and timeframes (a month of signals is only a few
    dozen trades), and the A- and U-track signals of one bar and side count as ONE event: their outcomes are
    nearly identical, so the confidence interval resamples events, not trades;
  * early / late = the older / newer half of the trades by entry time. A variant "helps" only if it earns more
    in BOTH halves and the 90% interval of the effect lies above zero; below MIN_EVENTS events no verdict is given
    at all. The number of variants tried is reported: at 90% about one in ten looks good by chance alone.

Candle coverage is the limit: candles.db only holds what the collector stored (1m about a month, 5m about six
weeks, 15m about four months at the time of writing and growing), so only the trades inside that window can be
replayed. A trade whose hold window is not fully covered, or has a hole in the stored candles, is dropped from
the baseline AND the variants and is counted.
"""

import asyncio
import logging
from typing import Callable, Dict, List, Optional, Tuple

import ccxt
import numpy as np

import candles
import config as _cfg
from sim_pool import SimPool
import signals as _sig

logger = logging.getLogger(__name__)

FILTER_KEYS = _sig.FILTER_KEYS
ALLOWED_DELAYS = ("1m", "5m", "15m")
DEFAULT_DELAYS = ("1m", "5m", "15m")
MIN_EVENTS = 30        # no verdict below this many independent events
BOOTSTRAP_N = 3000
BOOTSTRAP_SEED = 20261220

# name -> entry rule. adv = how far price moved AGAINST the entry by the end of the first `delay` candle, in
# units of the stop distance (negative = in favour); ext = the same for the candle's worst extreme.
RULES: List[Dict] = [
    {"name": "skip if live bar broke the SL", "kind": "guard", "x": None},
    {"name": "skip if drift >= 0.25 SL", "kind": "drift", "x": 0.25},
    {"name": "skip if drift >= 0.5 SL", "kind": "drift", "x": 0.5},
    {"name": "enter only if not against", "kind": "favour", "x": 0.0},
    {"name": "enter only if in favour >= 0.10 SL", "kind": "favour", "x": 0.10},
    {"name": "enter only if in favour >= 0.25 SL", "kind": "favour", "x": 0.25},
]


def parse_delays(raw: Optional[str]) -> List[str]:
    """'1m,5m' -> ['1m', '5m']; None/empty -> every delay. Raises ValueError on an unsupported one."""
    if not raw:
        return list(DEFAULT_DELAYS)
    out: List[str] = []
    for part in str(raw).replace(";", ",").split(","):
        p = part.strip().lower()
        if not p:
            continue
        if p not in ALLOWED_DELAYS:
            raise ValueError(f"{p!r} is not a supported delay (use one of {', '.join(ALLOWED_DELAYS)})")
        if p not in out:
            out.append(p)
    return out or list(DEFAULT_DELAYS)


def _first(mask: np.ndarray) -> int:
    idx = np.flatnonzero(mask)
    return int(idx[0]) if idx.size else len(mask)


def replay_fine(hi: np.ndarray, lo: np.ndarray, cl: np.ndarray, long_: bool, entry: float,
                sl: float, tp1: float, tp2: float, tp1_frac: float) -> Tuple[float, str]:
    """One trade over the candles AFTER entry, % of the entry price. Half of the position closes at TP1, the
    other half at TP2 / the moved stop / the last close. Returns (pnl, exit_type) with the bot's exit names."""
    n = len(hi)
    if n == 0:
        return 0.0, "cancelled"

    def leg(p: float) -> float:
        return ((p - entry) if long_ else (entry - p)) / entry * 100

    if long_:
        sl_t, tp1_t, tp2_t = lo <= sl, hi >= tp1, hi >= tp2
    else:
        sl_t, tp1_t, tp2_t = hi >= sl, lo <= tp1, lo <= tp2
    k = min(_first(sl_t), _first(tp1_t), _first(tp2_t))
    if k >= n:
        return leg(float(cl[-1])), "cancelled"
    moved = entry + tp1_frac * (tp1 - entry)  # the stop after TP1 (works for both sides)
    if sl_t[k] and (tp2_t[k] or not tp1_t[k]):
        return leg(sl), "sl"
    if sl_t[k] and tp1_t[k]:  # TP1 and the stop in one candle, TP2 not
        if _cfg.SAME_BAR_TP1_POLICY == "tp1_first":
            return (leg(tp1) + leg(moved)) / 2, "sl_after_tp1"
        return leg(sl), "sl"
    if tp2_t[k]:
        return (leg(tp1) + leg(tp2)) / 2, "tp"
    # TP1 only: from the next candle on the moved stop and TP2 decide, the stop wins a shared candle
    rest_sl = (lo[k + 1:] <= moved) if long_ else (hi[k + 1:] >= moved)
    a, b = _first(rest_sl), _first(tp2_t[k + 1:])
    m = n - k - 1
    if a >= m and b >= m:
        return (leg(tp1) + leg(float(cl[-1]))) / 2, "cancelled"
    if a <= b:
        return (leg(tp1) + leg(moved)) / 2, "sl_after_tp1"
    return (leg(tp1) + leg(tp2)) / 2, "tp"


def build_row(trade: Dict, entry: float, t0: int, series: Tuple[np.ndarray, ...], res_ms: int, tf_ms: int,
              max_hold: int, tp1_frac: float, fee: float) -> Tuple[Optional[Dict], Optional[str]]:
    """One taken trade at one delay. Returns (row, None) or (None, reason) with reason in
    before / open / gap (no usable candles for this trade)."""
    ts, hi, lo, cl = series
    if len(ts) == 0 or t0 < ts[0]:
        return None, "before"
    end = t0 + max_hold * tf_ms
    if end > ts[-1] + res_ms:
        return None, "open"
    i0 = int(np.searchsorted(ts, t0))
    i1 = int(np.searchsorted(ts, end))
    if i0 >= len(ts) or ts[i0] != t0 or i1 - i0 != (end - t0) // res_ms:
        return None, "gap"
    long_ = trade["side"] == "long"
    sgn = 1.0 if long_ else -1.0
    sl = entry - sgn * entry * float(trade["sl_pct"]) / 100
    tp1 = entry + sgn * entry * float(trade["tp1_pct"]) / 100
    tp2 = entry + sgn * entry * float(trade["tp2_pct"]) / 100
    dist = abs(entry - sl)
    if dist <= 0:
        return None, "gap"
    b_pnl, b_exit = replay_fine(hi[i0:i1], lo[i0:i1], cl[i0:i1], long_, entry, sl, tp1, tp2, tp1_frac)
    c, h0, l0 = float(cl[i0]), float(hi[i0]), float(lo[i0])
    adv_close = ((entry - c) if long_ else (c - entry)) / dist
    adv_ext = ((entry - l0) if long_ else (h0 - entry)) / dist
    past_tp1 = (c >= tp1) if long_ else (c <= tp1)
    v_net = None
    if adv_ext < 1.0 and not past_tp1 and i0 + 1 < i1:
        v_pnl, _v_exit = replay_fine(hi[i0 + 1:i1], lo[i0 + 1:i1], cl[i0 + 1:i1], long_, c, sl, tp1, tp2, tp1_frac)
        v_net = v_pnl - fee
    return {
        "ticker": trade["_ticker"], "tf": trade["_tf"], "side": trade["side"], "track": trade["track"],
        "idx": int(trade["idx"]), "t0": int(t0), "base": b_pnl - fee, "var": v_net,
        "adv_close": adv_close, "adv_ext": adv_ext, "past_tp1": bool(past_tp1),
        "same_exit": b_exit == trade["exit_type"],
    }, None


def _take(rule: Dict, r: Dict) -> bool:
    if r["var"] is None:  # the live bar broke the SL, or price was already past TP1: nothing to enter
        return False
    kind, x = rule["kind"], rule["x"]
    if kind == "guard":
        return True
    if kind == "drift":
        return r["adv_close"] < x
    return r["adv_close"] <= -x  # "favour"


def _verdict(n_events: int, d_early: float, d_late: float, lo: float, hi: float) -> str:
    if n_events < MIN_EVENTS:
        return "too_few"
    if d_early > 0 and d_late > 0 and lo > 0:
        return "helps"
    if d_early < 0 and d_late < 0 and hi < 0:
        return "hurts"
    return "mixed"


def analyze_rule(rows: List[Dict], rule: Dict, cutoff_t0: int, n_events: int, boots: int = BOOTSTRAP_N,
                 seed: int = BOOTSTRAP_SEED) -> Dict:
    """One entry rule over the pooled rows of one delay. Pure function of its arguments."""
    taken = [r for r in rows if _take(rule, r)]
    skipped = [r for r in rows if not _take(rule, r)]
    filter_gain = -sum(r["base"] for r in skipped)
    entry_shift = sum(r["var"] - r["base"] for r in taken)
    per_row = [((r["var"] - r["base"]) if _take(rule, r) else -r["base"], r) for r in rows]
    effect = sum(e for e, _ in per_row)
    d_early = sum(e for e, r in per_row if r["t0"] < cutoff_t0)
    d_late = sum(e for e, r in per_row if r["t0"] >= cutoff_t0)
    events: Dict[Tuple, float] = {}
    for e, r in per_row:
        key = (r["ticker"], r["tf"], r["side"], r["idx"])
        events[key] = events.get(key, 0.0) + e
    ev = np.array(list(events.values()), dtype=float)
    if len(ev) >= 2:
        rng = np.random.default_rng(seed)
        sums = rng.choice(ev, size=(boots, len(ev))).sum(axis=1)
        lo, hi = float(np.percentile(sums, 5)), float(np.percentile(sums, 95))
    else:
        lo = hi = float(ev.sum()) if len(ev) else 0.0
    return {
        "name": rule["name"], "kind": rule["kind"], "x": rule["x"],
        "taken": len(taken), "skipped": len(skipped),
        "effect": round(effect, 4), "filter_gain": round(filter_gain, 4), "entry_shift": round(entry_shift, 4),
        "d_early": round(d_early, 4), "d_late": round(d_late, 4), "ci90": [round(lo, 4), round(hi, 4)],
        "avg_skipped": round(-filter_gain / len(skipped), 4) if skipped else None,
        "avg_taken_base": round(sum(r["base"] for r in taken) / len(taken), 4) if taken else None,
        "verdict": _verdict(n_events, d_early, d_late, lo, hi),
    }


def analyze_delay(rows: List[Dict], drops: Dict[str, int], rules: Optional[List[Dict]] = None) -> Dict:
    """Everything for one delay: pooled rule results, a per-pair view, the baseline replay check."""
    rules = rules or RULES
    n = len(rows)
    events = {(r["ticker"], r["tf"], r["side"], r["idx"]) for r in rows}
    out: Dict = {
        "n_trades": n, "n_events": len(events), "dropped": dict(drops),
        "past_tp1": sum(1 for r in rows if r["past_tp1"]),
        "check": {"replayed": n, "same_exit": sum(1 for r in rows if r["same_exit"])},
        "baseline": {"total": round(sum(r["base"] for r in rows), 4),
                     "avg": round(sum(r["base"] for r in rows) / n, 4) if n else 0.0},
        "first_t0": min((r["t0"] for r in rows), default=None), "last_t0": max((r["t0"] for r in rows), default=None),
        "variants": [], "by_pair": {}, "consistent": [],
    }
    if not rows:
        return out
    t0s = sorted(r["t0"] for r in rows)
    cutoff = t0s[len(t0s) // 2]
    out["cutoff_t0"] = cutoff
    out["variants"] = [analyze_rule(rows, rule, cutoff, len(events)) for rule in rules]
    for ticker in sorted({r["ticker"] for r in rows}):
        sub = [r for r in rows if r["ticker"] == ticker]
        out["by_pair"][ticker] = {
            "n": len(sub),
            "variants": {rule["name"]: {
                "effect": round(sum(((r["var"] - r["base"]) if _take(rule, r) else -r["base"]) for r in sub), 4),
                "skipped": sum(1 for r in sub if not _take(rule, r))} for rule in rules},
        }
    for v in out["variants"]:
        if v["verdict"] == "helps":
            pairs = [t for t, p in out["by_pair"].items() if p["n"] >= 5]
            if pairs and all(out["by_pair"][t]["variants"][v["name"]]["effect"] > 0 for t in pairs):
                out["consistent"].append(v["name"])
    return out


async def run_confsim(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 9900,
                      progress: Optional[Callable[[int, int, str], None]] = None,
                      workers: Optional[int] = None, fee_pct: Optional[float] = None,
                      delays: Optional[List[str]] = None) -> Dict:
    """Dry run. Returns {"fee_pct","tp1_frac","max_hold","min_events","delays","rules","n_tests","bar_coverage",
    "candle_coverage","skipped","n_taken","data": {delay: analyze_delay(...)}}."""
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else fee_pct
    delays = [d for d in (delays or DEFAULT_DELAYS)]
    tp1_frac = _cfg.TP1_SL_FRACTION
    max_hold = _cfg.MAX_HOLD_BARS
    counters = {"done": 0, "total": len(tickers) * len(tfs) + len(delays)}
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []
    submitted: List[tuple] = []  # (ticker, tf, df, future)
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
                    logger.error(f"run_confsim: fetch error for {t} {f}: {e}")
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
                submitted.append((t, f, inputs["df"], fut))
        outcomes = await asyncio.gather(*(item[3] for item in submitted), return_exceptions=True)

    # the trades the bot would have taken, with their entry price and the close time of the signal bar
    trades: List[Tuple[Dict, float, int, int]] = []  # (trade, entry, t0, tf_ms)
    for (t, f, df, _fut), outcome in zip(submitted, outcomes):
        if isinstance(outcome, BaseException):
            logger.error(f"run_confsim: backtest error for {t} {f}: {outcome!r}")
            skipped.append({"ticker": t, "tf": f, "reason": f"backtest failed: {outcome!r}"})
            continue
        _count, history, _bars = outcome
        triggers = (history.pop("__stats__", None) or {}).get("trades", [])
        tf_ms = int(exchange.parse_timeframe(f) * 1000)
        for tr in _sig.replay_filter_set(triggers, _sig.current_filter_flags(t, f), f):
            if not (tr.get("sl_pct") and tr.get("tp1_pct") and tr.get("tp2_pct")):
                continue
            tr["_ticker"], tr["_tf"] = t, f
            i = int(tr["idx"])
            trades.append((tr, float(df["close"].iloc[i]), int(df["timestamp"].iloc[i]) + tf_ms, tf_ms))

    market = "futures" if _cfg.MARKET_MODE == "futures" else "spot"
    data: Dict[str, Dict] = {}
    candle_cov: List[Dict] = []
    min_t0 = min((t0 for _tr, _e, t0, _m in trades), default=None)
    if min_t0 is None:  # nothing to replay: do not read the candle tables for nothing
        skipped.append({"ticker": "-", "tf": "-", "reason": "no taken trades to replay"})
        delays = []
    for delay in delays:
        _sig._report_progress(progress, counters["done"], counters["total"], f"replaying {delay}")
        if not _cfg.CANDLES_ENABLED or delay not in _cfg.CANDLES_TIMEFRAMES:
            skipped.append({"ticker": "-", "tf": delay, "reason": f"{delay} candles are not collected (candle database off)"})
            counters["done"] += 1
            continue
        res_ms = int(candles.TF_MS[delay])
        series: Dict[str, Tuple[np.ndarray, ...]] = {}
        for t in tickers:
            try:
                rows_db = await asyncio.to_thread(candles.get_bars, market, t, delay, None,
                                                  (min_t0 - res_ms) if min_t0 is not None else None)
            except Exception as e:
                logger.error(f"run_confsim: candle read error for {t} {delay}: {e}")
                skipped.append({"ticker": t, "tf": delay, "reason": f"candle read failed: {e}"})
                continue
            if not rows_db:
                skipped.append({"ticker": t, "tf": delay, "reason": f"no {delay} candles stored"})
                continue
            a = np.asarray(rows_db, dtype=float)
            series[t] = (a[:, 0].astype("int64"), a[:, 2], a[:, 3], a[:, 4])  # ts, high, low, close
            candle_cov.append({"ticker": t, "delay": delay, "first_ms": int(a[0, 0]), "last_ms": int(a[-1, 0]),
                               "bars": len(a)})
        drops = {"before": 0, "open": 0, "gap": 0}

        def _build() -> List[Dict]:
            out: List[Dict] = []
            for tr, entry, t0, tf_ms in trades:
                s = series.get(tr["_ticker"])
                if s is None:
                    drops["before"] += 1
                    continue
                row, why = build_row(tr, entry, t0, s, res_ms, tf_ms, max_hold, tp1_frac, fee)
                if row is None:
                    drops[why] += 1
                else:
                    out.append(row)
            return out

        try:
            rows = await asyncio.to_thread(_build)
            data[delay] = await asyncio.to_thread(analyze_delay, rows, drops)
        except Exception as e:
            logger.error(f"run_confsim: analysis error for {delay}: {e}", exc_info=True)
            skipped.append({"ticker": "-", "tf": delay, "reason": f"analysis failed: {e}"})
        counters["done"] += 1
        _sig._report_progress(progress, counters["done"], counters["total"], f"finished {delay}")

    return {"fee_pct": fee, "tp1_frac": tp1_frac, "max_hold": max_hold, "min_events": MIN_EVENTS,
            "delays": delays, "rules": [r["name"] for r in RULES], "n_tests": len(delays) * len(RULES),
            "bar_coverage": bar_coverage, "candle_coverage": candle_cov, "skipped": skipped,
            "n_taken": len(trades), "data": data}
