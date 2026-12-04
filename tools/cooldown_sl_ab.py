"""
A/B of the cooldown after a full stop-out (config.COOLDOWN_AFTER_SL_BARS).

For every pair / timeframe it runs ONE trigger-table backtest (all filters off, so every
raw trigger is recorded with the filters that reject it - the same method !htfsim,
!autofilter and !walkfwd use), then replays the pair's CURRENT filter set on it with
different cooldowns after an "sl" exit (signals.replay_filter_set(cooldown_after_sl=N)).
COOLDOWN_BARS after every other exit stays as configured. Each value is compared with the
current COOLDOWN_BARS on net PnL (fee per trade deducted) in the older 60% (early) and the
newest 40% (late) of the history, with the noise of the trades the two variants do not
share (signals._diff_gain_noise).

Measurement only: nothing is written, no setting is touched.

Caveat: the replay keeps each trade's simulated outcome from the single backtest. A real
backtest with a longer cooldown would also feed fewer trades into the adaptive TP/SL
history, so treat a small gain as a hint, not a verdict.

Usage (from the repo root, DATA_DIR pointing at the folder with mufca.db / candles.db and
the json settings):

    DATA_DIR=/path/to/data python tools/cooldown_sl_ab.py --bars 9990 --values 2,3,4,6,8
    DATA_DIR=/path/to/data python tools/cooldown_sl_ab.py --offline   # no exchange calls

--offline serves candles from candles.db only (no tail from the exchange), so it needs no
network and the result is reproducible for a fixed database.
"""

import argparse
import asyncio
import json
import os
import sqlite3
import sys
from typing import Dict, List

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "app"))

import ccxt  # noqa: E402

import config as _cfg  # noqa: E402
import candles  # noqa: E402
import htfsim  # noqa: E402
import signals as _sig  # noqa: E402
from sim_pool import SimPool  # noqa: E402

FILTER_KEYS = _sig.FILTER_KEYS


class _OfflineExchange(ccxt.gate):
    """Serves candles from candles.db only; its 'now' is the newest stored 1m/1h bar."""

    def __init__(self, db_path: str):
        super().__init__({})
        self._db = db_path
        self._cache: Dict[tuple, list] = {}

    def _rows(self, symbol: str, tf: str) -> list:
        key = (symbol, tf)
        if key not in self._cache:
            con = sqlite3.connect(f"file:{self._db}?mode=ro", uri=True)
            try:
                self._cache[key] = [list(r) for r in con.execute(
                    "SELECT ts,o,h,l,c,v FROM candles WHERE market='futures' AND ticker=? AND tf=? ORDER BY ts",
                    (symbol, tf))]
            finally:
                con.close()
        return self._cache[key]

    def milliseconds(self):
        con = sqlite3.connect(f"file:{self._db}?mode=ro", uri=True)
        try:
            return int(con.execute("SELECT MAX(ts) FROM candles").fetchone()[0]) + 60_000
        finally:
            con.close()

    def fetch_ohlcv(self, symbol, timeframe="1m", since=None, limit=None, params={}):
        rows = self._rows(symbol, timeframe)
        if since is not None:
            rows = [r for r in rows if r[0] >= since]
        return rows[:limit] if limit else rows


def compare_cooldowns(triggers: List[Dict], tf: str, flags: Dict[str, bool], values: List[int],
                      first_idx: int, last_idx: int, cutoff: int, fee: float) -> Dict:
    """Pure function of its arguments: one pair/timeframe."""
    base_cd = _cfg.COOLDOWN_BARS
    traded: Dict[int, List[Dict]] = {}
    for v in sorted(set(values) | {base_cd}):
        traded[v] = htfsim._window(
            _sig.replay_filter_set(triggers, flags, tf, cooldown=base_cd, cooldown_after_sl=v), first_idx, last_idx)
    base = traded[base_cd]
    rows = []
    for v, tr in traded.items():
        early = [t for t in tr if t["idx"] < cutoff]
        late = [t for t in tr if t["idx"] >= cutoff]
        row = {"cooldown_after_sl": v, "is_base": v == base_cd,
               "total": htfsim._stats(tr, fee), "early": htfsim._stats(early, fee), "late": htfsim._stats(late, fee),
               "sl_exits": sum(1 for t in tr if t.get("exit_type") == "sl")}
        if v != base_cd:
            gain, noise = _sig._diff_gain_noise(base, tr, fee)
            d_early = htfsim._net(early, fee) - htfsim._net([t for t in base if t["idx"] < cutoff], fee)
            d_late = htfsim._net(late, fee) - htfsim._net([t for t in base if t["idx"] >= cutoff], fee)
            verdict = "helps" if (d_early > 0 and d_late > 0) else "hurts" if (d_early < 0 and d_late < 0) else "mixed"
            row["delta"] = {"gain": round(gain, 4), "noise": round(noise, 4),
                            "z": round(gain / noise, 2) if noise > 0 else None,
                            "early": round(d_early, 4), "late": round(d_late, 4),
                            "extra_trades": len(tr) - len(base), "verdict": verdict}
        rows.append(row)
    return {"base": base_cd, "variants": rows}


async def run(exchange, tickers, tfs, values, num_bars, fee, workers):
    off = {k: False for k in FILTER_KEYS}
    out: Dict[str, Dict] = {}
    skipped: List[Dict] = []
    jobs = []
    async with SimPool(workers) as pool:
        for t in tickers:
            for f in tfs:
                inputs = await asyncio.to_thread(_sig._prefetch_backtest_inputs, exchange, t, f, num_bars, False)
                if inputs["df"] is None:
                    skipped.append({"ticker": t, "tf": f, "reason": f"not enough bars ({inputs['bars_fetched']})"})
                    continue
                fut = pool.submit({
                    "ticker": t, "tf": f, "num_bars": num_bars, "tracks": _cfg.TRACKS,
                    "tp1_sl_fraction": None, "dry_run": True, "df": inputs["df"],
                    "compute_confidence": False, "benchmark_df": None, "htf_df": inputs["htf_df"],
                    "filter_overrides": off, "collect_stats": True, "trigger_table": True,
                })
                jobs.append((t, f, len(inputs["df"]), fut))
        await asyncio.gather(*[j[3] for j in jobs], return_exceptions=True)
    for t, f, n_bars, fut in jobs:
        try:
            _count, history, _bars = fut.result()
        except BaseException as e:  # noqa: BLE001 - one failed pair must not sink the study
            skipped.append({"ticker": t, "tf": f, "reason": f"backtest failed: {e!r}"})
            continue
        triggers = (history.pop("__stats__", None) or {}).get("trades", [])
        first_idx, last_idx = 50, n_bars - _cfg.MAX_HOLD_BARS
        cutoff = first_idx + int((last_idx - first_idx) * _cfg.AUTOTUNE_TRAIN_FRACTION)
        r = compare_cooldowns(triggers, f, _sig.current_filter_flags(t, f), values, first_idx, last_idx, cutoff, fee)
        r["bars"] = n_bars
        out.setdefault(t, {})[f] = r
    return {"fee_pct": fee, "cooldown_bars": _cfg.COOLDOWN_BARS, "values": values, "skipped": skipped, "results": out}


def _print(res: Dict) -> None:
    print(f"fee={res['fee_pct']}%  COOLDOWN_BARS={res['cooldown_bars']} (base)  skipped={res['skipped']}")
    pooled: Dict[int, Dict[str, float]] = {}
    for t, per_tf in res["results"].items():
        for tf, r in per_tf.items():
            print(f"\n== {t} {tf} ({r['bars']} bars)")
            for v in r["variants"]:
                T, E, L, d = v["total"], v["early"], v["late"], v.get("delta")
                extra = (f" | gain={d['gain']} z={d['z']} early={d['early']} late={d['late']} {d['verdict']}"
                         if d else "  <- base")
                print(f"  sl-cooldown {v['cooldown_after_sl']:>2}: n={T['n']:>3} net={T['total']:>8} "
                      f"avg={T['avg']:>7} win={T['win_rate']}{extra}")
                p = pooled.setdefault(v["cooldown_after_sl"], {"net": 0.0, "early": 0.0, "late": 0.0, "n": 0})
                p["net"] += T["total"]; p["early"] += E["total"]; p["late"] += L["total"]; p["n"] += T["n"]
    print("\n== pooled over all pairs/timeframes (net %, fee deducted)")
    for v, p in sorted(pooled.items()):
        print(f"  sl-cooldown {v:>2}: n={p['n']:>4} net={p['net']:>8.2f} early={p['early']:>8.2f} late={p['late']:>8.2f}")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--bars", type=int, default=9990)
    ap.add_argument("--values", default="2,3,4,6,8", help="cooldowns after an SL exit to compare (bars)")
    ap.add_argument("--pairs", default="BTC/USDT,ETH/USDT")
    ap.add_argument("--tfs", default="1h,4h")
    ap.add_argument("--fee", type=float, default=None, help="round-trip fee %% (default: AUTOTUNE_FEE_PCT)")
    ap.add_argument("--workers", type=int, default=None)
    ap.add_argument("--offline", action="store_true", help="candles.db only, no exchange calls")
    ap.add_argument("--out", default=None, help="also write the full result as JSON")
    a = ap.parse_args()

    values = sorted({int(x) for x in a.values.split(",") if x.strip()})
    if a.offline:
        exchange = _OfflineExchange(candles.DB_FILE)
    else:
        exchange = ccxt.gate({"enableRateLimit": True, "options": {"defaultType": "swap"}}) \
            if _cfg.MARKET_MODE == "futures" else ccxt.gate({"enableRateLimit": True})
    fee = _cfg.AUTOTUNE_FEE_PCT if a.fee is None else a.fee
    res = asyncio.run(run(exchange, [p.strip() for p in a.pairs.split(",")], [t.strip() for t in a.tfs.split(",")],
                          values, a.bars, fee, a.workers))
    _print(res)
    if a.out:
        with open(a.out, "w") as fh:
            json.dump(res, fh, indent=1, default=str)


if __name__ == "__main__":
    main()
