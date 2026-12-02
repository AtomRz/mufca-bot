"""
andsim.py - would blocking U-track entries that the Andean oscillator does not confirm have paid?
(`!andsim`, Lab -> "Andean confirmation of U-track", POST /api/andsim)

The U-track fires on a UT Bot flip alone; the A-track needs MFI + Andean. A U-track signal that
went straight to the stop made the question concrete: what did Andean show on that bar, and would
"no Andean confirmation -> no U-track entry" have saved money over the whole history? MEASUREMENT
ONLY: nothing is applied, no setting is touched.

Method (the same one htfsim / the filter tuner use):
  * one trigger-table backtest per pair / timeframe with every filter off, so every raw trigger is
    recorded together with the filters that would reject it, plus the per-bar indicator series;
  * the pair's CURRENT filter set decides which triggers are taken (signals.replay_filter_set) -
    that is the baseline;
  * for every candidate rule ("U-track entries in <scope> need Andean to agree") the unconfirmed U
    triggers are removed from the trigger table and the set is replayed. A rejected trigger does not
    occupy the track, so the next trigger can take its place - exactly what a live filter does;
  * baseline vs rule is compared on net PnL (fee per trade deducted) in the older 60% (early) and
    the newest 40% (late) of the history, with the noise of the trades the two do not share
    (signals._diff_gain_noise).

"Andean confirms the trade" has two readings, both tested:
  rel   - oscillator above its signal line for a long, below it for a short (the reading the
          autopsy uses and the one the A-track's crossovers are built from);
  sign  - bullish side dominant: oscillator above zero for a long, below zero for a short.

A rule "helps" a pair only if it makes more money than the baseline in BOTH windows and blocks
enough trades to mean something; the cross-pair check keeps the rules that help EVERY pair of the
same timeframe. Many (definition, scope) pairs are tested, so one that looks good by chance is
likely - which is why the cross-pair, both-windows bar is the only thing worth acting on.

Pure functions of arrays and lists (no network, no config reads, no files) except run_andsim().
"""

import asyncio
import logging
from datetime import datetime, timezone
from typing import Callable, Dict, List, Optional, Tuple

import numpy as np
import ccxt

import config as _cfg
from sim_pool import SimPool
import signals as _sig

logger = logging.getLogger(__name__)

FILTER_KEYS = _sig.FILTER_KEYS
TRACK = "u"
DEFINITIONS = ("rel", "sign")
DEFINITION_HELP = {
    "rel": "oscillator vs its signal line agrees with the trade side",
    "sign": "oscillator above/below zero agrees with the trade side",
}
# scope name -> (side or None, regime or None)
SCOPES: Dict[str, Tuple[Optional[str], Optional[str]]] = {
    "all": (None, None),
    "long": ("long", None),
    "short": ("short", None),
    "trend": (None, "TREND"),
    "long_trend": ("long", "TREND"),
    "short_trend": ("short", "TREND"),
}
SCOPE_HELP = {
    "all": "every U-track entry",
    "long": "U-track longs",
    "short": "U-track shorts",
    "trend": "U-track entries in the TREND regime",
    "long_trend": "U-track longs in the TREND regime",
    "short_trend": "U-track shorts in the TREND regime",
}
MIN_BLOCKED = 10      # a rule that would block fewer trades than this in total proves nothing
RECENT_TRADES = 12    # how many of the latest taken U trades are listed with their Andean state


def andean_confirms(osc: float, sig: float, side: str, definition: str) -> Optional[bool]:
    """True/False = Andean agrees/disagrees with the trade side; None = no usable value (NaN)."""
    if osc is None or sig is None or np.isnan(osc) or np.isnan(sig):
        return None
    if definition == "rel":
        return bool(osc > sig) if side == "long" else bool(osc < sig)
    if definition == "sign":
        return bool(osc > 0.0) if side == "long" else bool(osc < 0.0)
    raise ValueError(f"unknown Andean definition {definition!r}")


def in_scope(t: Dict, scope: str) -> bool:
    side, regime = SCOPES[scope]
    return t["track"] == TRACK and (side is None or t["side"] == side) and (regime is None or t.get("regime") == regime)


def _stats(trades: List[Dict], fee: float) -> Dict:
    s = _sig._window_stats(trades, fee)
    wins = sum(1 for t in trades if t.get("exit_type") in _sig._ABLATION_WIN_TYPES)
    s["win_rate"] = round(wins / len(trades), 4) if trades else 0.0
    return s


def _split(trades: List[Dict], cutoff: int) -> Tuple[List[Dict], List[Dict]]:
    return [t for t in trades if t["idx"] < cutoff], [t for t in trades if t["idx"] >= cutoff]


def _net(trades: List[Dict], fee: float) -> float:
    return float(sum(_sig._net_pnls(trades, fee)))


def _full_stats(trades: List[Dict], cutoff: int, fee: float) -> Dict:
    early, late = _split(trades, cutoff)
    return {"total": _stats(trades, fee), "early": _stats(early, fee), "late": _stats(late, fee)}


def _ts_iso(ts_ms: int) -> str:
    return datetime.fromtimestamp(int(ts_ms) / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def recent_trades(series: Dict, trades: List[Dict], fee: float, limit: int = RECENT_TRADES) -> List[Dict]:
    """The latest taken U-track trades with the Andean state on their signal bar - the view that
    answers 'what did Andean show when this one fired?'."""
    out: List[Dict] = []
    for t in [x for x in trades if x["track"] == TRACK][-limit:]:
        i = t["idx"]
        osc, sg = float(series["and_osc"][i]), float(series["and_sig"][i])
        out.append({
            "ts": _ts_iso(series["ts"][i]), "side": t["side"], "regime": t.get("regime"),
            "net": round(float(t["moved_pct"]) - fee, 3), "exit_type": t.get("exit_type"),
            "osc": round(osc, 4), "sig": round(sg, 4),
            "rel": andean_confirms(osc, sg, t["side"], "rel"),
            "sign": andean_confirms(osc, sg, t["side"], "sign"),
        })
    return out


def compare_rules(series: Dict, triggers: List[Dict], flags: Dict[str, bool], tf: str,
                  first_idx: int, last_idx: int, cutoff: int, fee: float) -> Dict:
    """One pair/timeframe. `series` needs "and_osc", "and_sig", "ts"; `triggers` is the trigger
    table (backtest_history(trigger_table=True) -> stats["trades"]); `flags` the filter set that
    defines the baseline. Pure function of its arguments."""
    osc, sg = series["and_osc"], series["and_sig"]

    def window(trades: List[Dict]) -> List[Dict]:
        return [t for t in trades if first_idx <= t["idx"] < last_idx]

    base_trades = window(_sig.replay_filter_set(triggers, flags, tf))

    def confirmed(t: Dict, definition: str) -> Optional[bool]:
        return andean_confirms(float(osc[t["idx"]]), float(sg[t["idx"]]), t["side"], definition)

    rows: List[Dict] = []
    for definition in DEFINITIONS:
        for scope in SCOPES:
            scoped = [t for t in base_trades if in_scope(t, scope)]
            conf = [t for t in scoped if confirmed(t, definition) is True]
            unconf = [t for t in scoped if confirmed(t, definition) is False]
            unknown = len(scoped) - len(conf) - len(unconf)

            def rejected(t: Dict, _d=definition, _s=scope) -> bool:
                return in_scope(t, _s) and confirmed(t, _d) is False

            kept_triggers = [t for t in triggers if not rejected(t)]
            rule_trades = window(_sig.replay_filter_set(kept_triggers, flags, tf))
            b_early, b_late = _split(base_trades, cutoff)
            r_early, r_late = _split(rule_trades, cutoff)
            gain, noise = _sig._diff_gain_noise(base_trades, rule_trades, fee)
            d_early = _net(r_early, fee) - _net(b_early, fee)
            d_late = _net(r_late, fee) - _net(b_late, fee)
            ue, ul = _split(unconf, cutoff)
            if len(unconf) < MIN_BLOCKED or not ue or not ul:
                verdict = "too_few"
            elif d_early > 0 and d_late > 0:
                verdict = "helps"
            elif d_early < 0 and d_late < 0:
                verdict = "hurts"
            else:
                verdict = "mixed"
            rows.append({
                "definition": definition, "scope": scope,
                "confirmed": _full_stats(conf, cutoff, fee),
                "unconfirmed": _full_stats(unconf, cutoff, fee),
                "unknown": unknown,
                "rule": _full_stats(rule_trades, cutoff, fee),
                "delta": {
                    "gain": round(gain, 4), "noise": round(noise, 4),
                    "z": round(gain / noise, 2) if noise > 0 else None,
                    "early": round(d_early, 4), "late": round(d_late, 4),
                    "blocked": len(unconf), "extra_trades": len(rule_trades) - len(base_trades),
                    "verdict": verdict,
                },
            })
    return {"baseline": _full_stats(base_trades, cutoff, fee),
            "baseline_u": _full_stats([t for t in base_trades if t["track"] == TRACK], cutoff, fee),
            "rules": rows, "tested": len(rows),
            "recent": recent_trades(series, base_trades, fee)}


def cross_consistency(results: Dict[str, Dict[str, Dict]]) -> List[Dict]:
    """Rules that 'help' on EVERY pair of one timeframe (needs 2+ pairs on that timeframe)."""
    by_tf: Dict[str, Dict[Tuple[str, str], Dict[str, str]]] = {}
    for ticker, per_tf in results.items():
        for tf, r in per_tf.items():
            for row in r["rules"]:
                by_tf.setdefault(tf, {}).setdefault((row["definition"], row["scope"]), {})[ticker] = row["delta"]["verdict"]
    out: List[Dict] = []
    for tf, rules in by_tf.items():
        for (definition, scope), per_pair in rules.items():
            if len(per_pair) >= 2 and all(v == "helps" for v in per_pair.values()):
                out.append({"tf": tf, "definition": definition, "scope": scope, "pairs": sorted(per_pair)})
    return out


async def run_andsim(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 6000,
                     progress: Optional[Callable[[int, int, str], None]] = None,
                     workers: Optional[int] = None, fee_pct: Optional[float] = None) -> Dict:
    """Dry run. Returns {"fee_pct","train_fraction","definitions","scopes","bar_coverage","skipped",
    "results": {ticker: {tf: compare_rules(...) + {"bars"}}}, "consistent": [...]}."""
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else fee_pct
    counters = {"done": 0, "total": len(tickers) * len(tfs)}
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []
    submitted: List[tuple] = []  # (ticker, tf, bars, future)
    off = {k: False for k in FILTER_KEYS}  # every raw trigger recorded; filters are replayed below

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
                    logger.error(f"run_andsim: fetch error for {t} {f}: {e}")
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
            logger.error(f"run_andsim: backtest error for {t} {f}: {outcome!r}")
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
        try:
            r = await asyncio.to_thread(
                compare_rules, series, triggers, _sig.current_filter_flags(t, f), f, first_idx, last_idx, cutoff, fee)
        except Exception as e:
            logger.error(f"run_andsim: analysis error for {t} {f}: {e}", exc_info=True)
            skipped.append({"ticker": t, "tf": f, "reason": f"analysis failed: {e}"})
            continue
        r["bars"] = n_bars
        results.setdefault(t, {})[f] = r

    return {"fee_pct": fee, "train_fraction": _cfg.AUTOTUNE_TRAIN_FRACTION,
            "definitions": DEFINITION_HELP, "scopes": SCOPE_HELP, "min_blocked": MIN_BLOCKED,
            "bar_coverage": bar_coverage, "skipped": skipped, "results": results,
            "consistent": cross_consistency(results)}
