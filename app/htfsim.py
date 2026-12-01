"""
htfsim.py - which higher timeframe should a trading timeframe's HTF filter look at? (`!htfsim`,
Lab -> "HTF timeframe", POST /api/htfsim)

Today one HTF (config.HTF_BIAS, default 1d) serves every trading timeframe. For 1h that is 24x
the timeframe, 4h would be 4x. This measures it instead of guessing: MEASUREMENT ONLY, nothing is
applied, no setting is touched.

Method (the same one the filter tuner and the walk-forward use):
  * one trigger-table backtest per pair / timeframe / candidate HTF, all filters off so every raw
    trigger is recorded together with the filters that would reject it (the HTF filter's verdict
    is the only thing that differs between the candidate runs);
  * the pair's CURRENT filter set (with the HTF filter forced on) is replayed on each candidate's
    triggers (signals.replay_filter_set: one position per track, cooldown - exactly like the
    backtest), plus the "HTF filter off" variant for reference;
  * every candidate is compared with the current HTF on net PnL (fee per trade deducted) in the
    older 60% (early) and the newest 40% (late) of the history, with the noise of the trades the
    two variants do not share (signals._diff_gain_noise).

A candidate "helps" a pair only if it makes more money than the current HTF in BOTH windows; the
cross-pair check keeps the ones that help EVERY pair of the same timeframe.
"""

import asyncio
import logging
from typing import Callable, Dict, List, Optional

import ccxt

import config as _cfg
from sim_pool import SimPool
import signals as _sig

logger = logging.getLogger(__name__)

FILTER_KEYS = _sig.FILTER_KEYS
DEFAULT_CANDIDATES = ("4h",)
ALLOWED_HTF = ("2h", "4h", "6h", "12h", "1d", "3d", "1w")  # same list config.load_htf() accepts
DIR_SUFFIX = " dir"  # variant name suffix: HTF by FRAMA channel direction instead of close vs line
OFF = "off"  # name of the "HTF filter switched off" variant


def parse_candidates(raw: Optional[str]) -> List[str]:
    """'4h,6h' -> ['4h', '6h']; None/empty -> the default. Raises ValueError on an unknown timeframe."""
    if not raw:
        return list(DEFAULT_CANDIDATES)
    out: List[str] = []
    for part in str(raw).replace(";", ",").split(","):
        p = part.strip().lower()
        if not p:
            continue
        if p not in ALLOWED_HTF:
            raise ValueError(f"{p!r} is not a supported HTF (use one of {', '.join(ALLOWED_HTF)})")
        if p not in out:
            out.append(p)
    return out or list(DEFAULT_CANDIDATES)


def _window(trades: List[Dict], lo: int, hi: int) -> List[Dict]:
    return [t for t in trades if lo <= t["idx"] < hi]


def _stats(trades: List[Dict], fee: float) -> Dict:
    s = _sig._window_stats(trades, fee)
    wins = sum(1 for t in trades if t.get("exit_type") in _sig._ABLATION_WIN_TYPES)
    s["win_rate"] = round(wins / len(trades), 4) if trades else 0.0
    return s


def _net(trades: List[Dict], fee: float) -> float:
    return float(sum(_sig._net_pnls(trades, fee)))


def compare_htf(trigger_sets: Dict[str, List[Dict]], base: str, tf: str, flags: Dict[str, bool],
                first_idx: int, last_idx: int, cutoff: int, fee: float) -> Dict:
    """One pair/timeframe. trigger_sets = {htf name: trigger table of the backtest run with that HTF};
    base = the name of the current HTF. Pure function of its arguments."""
    on = dict(flags)
    on["htf"] = True
    off = dict(flags)
    off["htf"] = False

    traded: Dict[str, List[Dict]] = {}
    for name, trig in trigger_sets.items():
        traded[name] = _window(_sig.replay_filter_set(trig, on, tf), first_idx, last_idx)
    # with the filter off the HTF series does not matter, any run's triggers give the same trades
    traded[OFF] = _window(_sig.replay_filter_set(trigger_sets[base], off, tf), first_idx, last_idx)

    base_trades = traded[base]
    rows: List[Dict] = []
    for name in list(trigger_sets) + [OFF]:
        tr = traded[name]
        early = [t for t in tr if t["idx"] < cutoff]
        late = [t for t in tr if t["idx"] >= cutoff]
        row: Dict = {
            "name": name, "is_base": name == base,
            "total": _stats(tr, fee), "early": _stats(early, fee), "late": _stats(late, fee),
        }
        if name != base:
            gain, noise = _sig._diff_gain_noise(base_trades, tr, fee)
            b_early = [t for t in base_trades if t["idx"] < cutoff]
            b_late = [t for t in base_trades if t["idx"] >= cutoff]
            d_early = _net(early, fee) - _net(b_early, fee)
            d_late = _net(late, fee) - _net(b_late, fee)
            if d_early > 0 and d_late > 0:
                verdict = "helps"
            elif d_early < 0 and d_late < 0:
                verdict = "hurts"
            else:
                verdict = "mixed"
            row["delta"] = {
                "gain": round(gain, 4), "noise": round(noise, 4),
                "z": round(gain / noise, 2) if noise > 0 else None,
                "early": round(d_early, 4), "late": round(d_late, 4),
                "extra_trades": len(tr) - len(base_trades), "verdict": verdict,
            }
        rows.append(row)
    return {"base": base, "htf_filter_on_live": bool(flags.get("htf")), "variants": rows}


def cross_consistency(results: Dict[str, Dict[str, Dict]]) -> List[Dict]:
    """Variants that 'help' on EVERY pair of one timeframe (needs 2+ pairs on that timeframe)."""
    by_tf: Dict[str, Dict[str, Dict[str, str]]] = {}
    for ticker, per_tf in results.items():
        for tf, r in per_tf.items():
            for row in r["variants"]:
                if row.get("delta"):
                    by_tf.setdefault(tf, {}).setdefault(row["name"], {})[ticker] = row["delta"]["verdict"]
    out: List[Dict] = []
    for tf, names in by_tf.items():
        for name, per_pair in names.items():
            if len(per_pair) >= 2 and all(v == "helps" for v in per_pair.values()):
                out.append({"tf": tf, "htf": name, "pairs": sorted(per_pair)})
    return out


async def run_htfsim(exchange: ccxt.Exchange, tickers: List[str], tfs: List[str], num_bars: int = 6000,
                     progress: Optional[Callable[[int, int, str], None]] = None,
                     workers: Optional[int] = None, fee_pct: Optional[float] = None,
                     candidates: Optional[List[str]] = None, direction: bool = True) -> Dict:
    """Dry run. Returns {"fee_pct","train_fraction","base_htf": {tf: current HTF},"candidates","bar_coverage","skipped",
    "results": {ticker: {tf: compare_htf(...) + {"bars", "htf_bars": {name: n}}}}, "consistent": [...]}."""
    fee = _cfg.AUTOTUNE_FEE_PCT if fee_pct is None else fee_pct
    cands = [c for c in (candidates or DEFAULT_CANDIDATES)]
    counters = {"done": 0, "total": 0}
    mult = 2 if direction else 1  # each HTF is run by line (live) and, optionally, by FRAMA direction
    bar_coverage: List[Dict] = []
    skipped: List[Dict] = []
    submitted: List[tuple] = []  # (ticker, tf, df, {name: bars}, [(name, future)])
    off = {k: False for k in FILTER_KEYS}

    def _on_done(label: str):
        def cb(_fut):
            counters["done"] += 1
            _sig._report_progress(progress, counters["done"], counters["total"], f"finished {label}")
        return cb

    counters["total"] = len(tickers) * len(tfs) * (1 + len(cands)) * mult
    _sig._report_progress(progress, 0, counters["total"], "starting")
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                base = _cfg.htf_for(f)  # the HTF this timeframe really uses (global or its own)
                tf_ms = int(exchange.parse_timeframe(f) * 1000)
                names = [base] + [c for c in cands if c != base and int(exchange.parse_timeframe(c) * 1000) > tf_ms]
                unused = len(cands) + 1 - len(names)
                if len(names) < 2 and not direction:  # with direction on, the base's own 'dir' variant is a comparison
                    skipped.append({"ticker": t, "tf": f,
                                    "reason": f"no candidate HTF above {f} to compare with {base}"})
                    counters["total"] -= (len(cands) + 1) * mult
                    continue
                counters["total"] -= (unused) * mult
                _sig._report_progress(progress, counters["done"], counters["total"], f"fetching {t} {f}")
                try:
                    inputs = await asyncio.to_thread(_sig._prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                except Exception as e:
                    logger.error(f"run_htfsim: fetch error for {t} {f}: {e}")
                    skipped.append({"ticker": t, "tf": f, "reason": f"data fetch failed: {e}"})
                    counters["total"] -= (len(names)) * mult
                    continue
                bar_coverage.append({"ticker": t, "tf": f, "requested": num_bars, "got": inputs["bars_fetched"]})
                if inputs["df"] is None:
                    skipped.append({"ticker": t, "tf": f,
                                    "reason": f"not enough history (got {inputs['bars_fetched']} bars)"})
                    counters["total"] -= (len(names)) * mult
                    continue
                frames: Dict[str, object] = {base: inputs["htf_df"]}
                for name in names[1:]:
                    try:
                        bars = await asyncio.to_thread(_sig._fetch_htf_bars, exchange, t, f, name, num_bars)
                        frames[name] = _sig.parse_ohlcv(bars) if bars and len(bars) >= 100 else None
                    except Exception as e:
                        logger.error(f"run_htfsim: HTF fetch error for {t} {f} {name}: {e}")
                        frames[name] = None
                if frames[base] is None:
                    skipped.append({"ticker": t, "tf": f, "reason": f"no {base} bars for the current HTF"})
                    counters["total"] -= (len(names)) * mult
                    continue
                futs: List[tuple] = []
                for name in names:
                    if frames.get(name) is None:
                        skipped.append({"ticker": t, "tf": f, "reason": f"{name} candidate skipped: not enough {name} bars"})
                        counters["total"] -= mult
                        continue
                    for label, mode in ((name, None),) + (((f"{name}{DIR_SUFFIX}", "direction"),) if direction else ()):
                        fut = pool.submit({
                            "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                            "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                            "compute_confidence": False, "benchmark_df": None, "htf_df": frames[name],
                            "htf_mode": mode, "filter_overrides": off, "collect_stats": True, "trigger_table": True,
                        })
                        fut.add_done_callback(_on_done(f"{t} {f} HTF {label}"))
                        futs.append((label, fut))
                submitted.append((t, f, inputs["df"], {n: len(frames[n]) for n in frames if frames[n] is not None}, futs))

        flat = [fut for item in submitted for _n, fut in item[4]]
        await asyncio.gather(*flat, return_exceptions=True)

    results: Dict[str, Dict] = {}
    for t, f, df, htf_bars, futs in submitted:
        base = _cfg.htf_for(f)
        trigger_sets: Dict[str, List[Dict]] = {}
        failed = False
        for name, fut in futs:
            try:
                outcome = fut.result()
            except BaseException as e:  # noqa: BLE001 - a failed worker must not sink the whole study
                logger.error(f"run_htfsim: backtest error for {t} {f} HTF {name}: {e!r}")
                skipped.append({"ticker": t, "tf": f, "reason": f"backtest failed for HTF {name}: {e!r}"})
                if name == base:
                    failed = True
                continue
            _count, history, _bars = outcome
            trigger_sets[name] = (history.pop("__stats__", None) or {}).get("trades", [])
        if failed or base not in trigger_sets or len(trigger_sets) < 2:
            continue
        n_bars = len(df)
        first_idx, last_idx = 50, n_bars - _cfg.MAX_HOLD_BARS
        if last_idx - first_idx < 200:
            skipped.append({"ticker": t, "tf": f, "reason": f"not enough history (got {n_bars} bars)"})
            continue
        cutoff = first_idx + int((last_idx - first_idx) * _cfg.AUTOTUNE_TRAIN_FRACTION)
        try:
            r = await asyncio.to_thread(
                compare_htf, trigger_sets, base, f, _sig.current_filter_flags(t, f), first_idx, last_idx, cutoff, fee)
        except Exception as e:
            logger.error(f"run_htfsim: analysis error for {t} {f}: {e}", exc_info=True)
            skipped.append({"ticker": t, "tf": f, "reason": f"analysis failed: {e}"})
            continue
        r["bars"] = n_bars
        r["htf_bars"] = htf_bars
        results.setdefault(t, {})[f] = r

    return {"fee_pct": fee, "train_fraction": _cfg.AUTOTUNE_TRAIN_FRACTION,
            "base_htf": {f: _cfg.htf_for(f) for f in tfs},
            "candidates": cands, "bar_coverage": bar_coverage, "skipped": skipped, "results": results,
            "consistent": cross_consistency(results)}
