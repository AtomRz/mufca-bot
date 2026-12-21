"""
testnet_trader.py - mirrors the bot's A-/U-track trades on the Gate.io TESTNET (demo trading).

WHAT IT DOES
  The bot stays a signal bot: it opens, moves and closes its own model trades exactly as before.
  When the header switch is ON, this module copies each new trade onto the Gate TESTNET account:

    entry     market order, `margin_usdt` of margin x the leverage the signal recommends
    stop      exchange-side stop-market (reduce-only), for the whole position
    TP1       resting limit (reduce-only) for half of the contracts
    TP2       resting limit (reduce-only) for the rest
    after TP1 fills, the stop is replaced by the one the bot moves to (TP1_SL_MODE), for what is left

  Nothing is event-driven: sync() is called once per scan and brings the exchange in line with the
  bot's trade state, so a restart, a missed scan or a repeated call can not open a trade twice.

SAFETY
  * TESTNET ONLY. The client is built in sandbox mode and refuses to work if the futures URL is not a
    testnet one. There is no setting that points it at the real exchange.
  * Keys come from the environment (GATE_TESTNET_KEY / GATE_TESTNET_SECRET), never from a file.
  * Every exchange error is caught and logged; this module can not break the scanner.
  * If the protective stop can not be placed after an entry, the position is closed at once.
  * One testnet position per ticker at a time (one-way mode): a signal that arrives while the ticker
    is busy is recorded as "skipped" and not retried. A trade that is already stale when the switch is
    turned on (price moved more than 25% of its stop distance away from the entry) is skipped too.
  * Switch OFF = no NEW trades; trades that are already open keep being managed until they close.

The record of every mirrored trade lives in the `testnet_trades` document (web: "Testnet" tab).
Results are testnet fills: spread, depth and slippage differ from the real market.
"""

import asyncio
import copy
import logging
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional

import ccxt

import config as _cfg
import storage

logger = logging.getLogger(__name__)

ENV_KEY = "GATE_TESTNET_KEY"
ENV_SECRET = "GATE_TESTNET_SECRET"
DOC_NAME = "testnet_trades"
MAX_RECORDS = 300
STALE_RISK_FRACTION = 0.25      # skip an entry when price is farther than this share of the stop distance from the signal entry
STATUS_OPEN, STATUS_CLOSED, STATUS_SKIPPED, STATUS_ERROR = "open", "closed", "skipped", "error"

_lock = threading.RLock()       # guards the exchange client, the records and every sync
_exchange: Optional[Any] = None
_records: Optional[Dict[str, Dict]] = None


# ── client ────────────────────────────────────────────────────────────
def has_keys() -> bool:
    return bool(os.environ.get(ENV_KEY, "").strip() and os.environ.get(ENV_SECRET, "").strip())


def build_client() -> Any:
    """A ccxt Gate client in sandbox mode. Raises RuntimeError if keys are missing or if, for any
    reason, the futures endpoint is not the testnet one."""
    if not has_keys():
        raise RuntimeError(f"{ENV_KEY} / {ENV_SECRET} are not set in the container environment")
    ex = ccxt.gate({
        "apiKey": os.environ[ENV_KEY].strip(),
        "secret": os.environ[ENV_SECRET].strip(),
        "enableRateLimit": True,
        "options": {"defaultType": "swap"},
    })
    ex.set_sandbox_mode(True)
    urls = _all_api_urls(ex)
    bad = [u for u in urls if "testnet" not in u]
    if not urls or bad or not getattr(ex, "options", {}).get("sandboxMode"):
        raise RuntimeError(f"refusing to trade: the exchange client is not fully on the testnet (not testnet: {bad[:3] or 'no endpoints / sandbox flag off'})")
    return ex


def _all_api_urls(ex) -> List[str]:
    """Every API endpoint URL of the client (ccxt nests them: api -> public/private -> section)."""
    out: List[str] = []

    def walk(node):
        if isinstance(node, str):
            out.append(node)
        elif isinstance(node, dict):
            for v in node.values():
                walk(v)
    walk((ex.urls or {}).get("api"))
    return out


def endpoint(ex) -> str:
    api = (ex.urls or {}).get("api") or {}
    return str(((api.get("private") or api).get("futures")) or "")


def _get_exchange() -> Any:
    global _exchange
    with _lock:
        if _exchange is None:
            ex = build_client()
            ex.load_markets()
            _exchange = ex
        return _exchange


def reset_client() -> None:
    global _exchange
    with _lock:
        _exchange = None


# ── records ───────────────────────────────────────────────────────────
def _load() -> Dict[str, Dict]:
    global _records
    with _lock:
        if _records is None:
            data = storage.doc_load(DOC_NAME, [])
            _records = {r["key"]: r for r in data if isinstance(r, dict) and r.get("key")}
        return _records


def _save() -> None:
    with _lock:
        recs = sorted(_load().values(), key=lambda r: r.get("opened_ms") or r.get("created_ms") or 0)
        for old in recs[:-MAX_RECORDS]:
            _load().pop(old["key"], None)
        storage.doc_save(DOC_NAME, recs[-MAX_RECORDS:])


def list_records(limit: int = 100) -> List[Dict]:
    with _lock:
        recs = sorted(_load().values(), key=lambda r: r.get("created_ms") or 0, reverse=True)
        return copy.deepcopy(recs[:limit])


def _key(ticker: str, tf: str, track: str, bar_opened_time: Any) -> str:
    return f"{ticker}|{tf}|{track}|{bar_opened_time}"


def _open_records(ticker: Optional[str] = None, tf: Optional[str] = None) -> List[Dict]:
    return [r for r in _load().values() if r.get("status") == STATUS_OPEN
            and (ticker is None or r["ticker"] == ticker) and (tf is None or r["tf"] == tf)]


def has_open(ticker: str, tf: str) -> bool:
    with _lock:
        return bool(_open_records(ticker, tf))


def summary() -> Dict:
    """Totals over closed testnet trades (USDT, after fees where the exchange reported them)."""
    with _lock:
        closed = [r for r in _load().values() if r.get("status") == STATUS_CLOSED and r.get("pnl_usdt") is not None]
        wins = sum(1 for r in closed if r["pnl_usdt"] > 0)
        return {
            "closed": len(closed),
            "open": len(_open_records()),
            "wins": wins,
            "win_rate": round(wins / len(closed), 4) if closed else None,
            "pnl_usdt": round(sum(r["pnl_usdt"] for r in closed), 4),
            "fees_usdt": round(sum(r.get("fees_usdt") or 0.0 for r in closed), 4),
        }


# ── small exchange helpers (blocking) ─────────────────────────────────
def _symbol(ticker: str) -> str:
    return f"{ticker}:USDT"


def _position_contracts(ex, symbol: str) -> Optional[float]:
    """Absolute size of the open position in contracts, 0.0 if flat, None if it could not be read."""
    try:
        for p in ex.fetch_positions([symbol]) or []:
            if p.get("symbol") == symbol:
                return abs(float(p.get("contracts") or 0.0))
        return 0.0
    except Exception as e:
        logger.warning(f"[TESTNET] fetch_positions({symbol}) failed: {e}")
        return None


def _entry_from_position(ex, symbol: str) -> Optional[float]:
    try:
        for p in ex.fetch_positions([symbol]) or []:
            if p.get("symbol") == symbol and p.get("entryPrice"):
                return float(p["entryPrice"])
    except Exception as e:
        logger.warning(f"[TESTNET] could not read the entry price of {symbol}: {e}")
    return None


def _cancel(ex, symbol: str, order_id: Optional[str], trigger: bool = False) -> None:
    if not order_id:
        return
    try:
        ex.cancel_order(order_id, symbol, {"trigger": True} if trigger else {})
    except Exception as e:  # already filled / cancelled is the normal case
        logger.info(f"[TESTNET] cancel {order_id} ({symbol}): {e}")


def _place_stop(ex, symbol: str, close_side: str, contracts: float, price: float) -> str:
    o = ex.create_order(symbol, "market", close_side, contracts, None, {"stopLossPrice": price, "reduceOnly": True})
    return str(o["id"])


def _place_limit(ex, symbol: str, close_side: str, contracts: float, price: float) -> str:
    o = ex.create_order(symbol, "limit", close_side, contracts, price, {"reduceOnly": True})
    return str(o["id"])


def _flatten(ex, symbol: str, close_side: str, contracts: float) -> None:
    ex.create_order(symbol, "market", close_side, contracts, None, {"reduceOnly": True})


def _fills_since(ex, symbol: str, since_ms: int) -> List[Dict]:
    try:
        return ex.fetch_my_trades(symbol, since_ms - 5_000, 200) or []
    except Exception as e:
        logger.warning(f"[TESTNET] fetch_my_trades({symbol}) failed: {e}")
        return []


def _settle(ex, rec: Dict) -> None:
    """Fills the realised result of a flat position from the account's own fills."""
    market = ex.market(rec["symbol"])
    cs = float(market.get("contractSize") or 1.0)
    direction = 1 if rec["side"] == "long" else -1
    entry_side = "buy" if rec["side"] == "long" else "sell"
    fills = [f for f in _fills_since(ex, rec["symbol"], int(rec["opened_ms"])) if (f.get("timestamp") or 0) >= rec["opened_ms"] - 5_000]
    entries = [f for f in fills if f.get("side") == entry_side]
    exits = [f for f in fills if f.get("side") != entry_side]
    fees = sum(float((f.get("fee") or {}).get("cost") or 0.0) for f in fills)
    e_qty = sum(float(f["amount"]) for f in entries)
    x_qty = sum(float(f["amount"]) for f in exits)
    if not entries or not exits or e_qty <= 0 or x_qty <= 0:
        rec["pnl_note"] = "fills not found - result not computed"
        return
    e_px = sum(float(f["price"]) * float(f["amount"]) for f in entries) / e_qty
    x_px = sum(float(f["price"]) * float(f["amount"]) for f in exits) / x_qty
    gross = sum(float(f["amount"]) * cs * direction * (float(f["price"]) - e_px) for f in exits)
    rec["entry_fill"] = round(e_px, 8)
    rec["exit_avg"] = round(x_px, 8)
    rec["last_exit_px"] = float(sorted(exits, key=lambda f: f.get("timestamp") or 0)[-1]["price"])
    rec["fees_usdt"] = round(fees, 6)
    rec["pnl_usdt"] = round(gross - fees, 6)
    rec["pnl_pct_margin"] = round((gross - fees) / rec["margin_usdt"] * 100.0, 3) if rec.get("margin_usdt") else None


def _label_exit(rec: Dict) -> str:
    """Which level the last exit fill is nearest to."""
    px = rec.get("last_exit_px")
    if px is None:
        return "closed"
    levels = {"tp": rec["tp2"], "sl": rec.get("sl_current") or rec["sl"]}
    if not rec.get("tp1_filled"):
        levels["tp1"] = rec["tp1"]
    name = min(levels, key=lambda k: abs(levels[k] - px))
    if name == "sl" and rec.get("tp1_filled"):
        return "sl_after_tp1"
    return name


# ── schedule ──────────────────────────────────────────────────────────
def schedule_block(now: Optional[float] = None) -> Optional[str]:
    """Why a NEW trade may not open right now (day of the week not ticked / NYSE holiday), else None.
    The day is the UTC weekday. Open trades are not affected."""
    ts = time.time() if now is None else now
    wd = time.gmtime(ts).tm_wday          # 0 = Monday
    if not _cfg.TESTNET_DAYS[wd]:
        return f"not traded on {_cfg.TESTNET_WEEKDAYS[wd]} (testnet schedule)"
    if _cfg.TESTNET_SKIP_HOLIDAYS:
        import market_hours
        name = market_hours.nyse_holiday_today(ts)
        if name:
            return f"not traded on a holiday: {name} (testnet schedule)"
    return None


# ── open ──────────────────────────────────────────────────────────────
def _skipped(rec: Dict, reason: str) -> Dict:
    rec["status"] = STATUS_SKIPPED
    rec["note"] = reason
    return {"kind": "skipped", "rec": copy.deepcopy(rec)}


def _open(ex, rec: Dict, trade: Dict, margin: float) -> Dict:
    """Opens the mirror of `trade`; mutates and returns an event for `rec`."""
    sym = rec["symbol"]
    side = trade["side"]
    direction = 1 if side == "long" else -1
    entry, sl, tp1, tp2 = float(trade["entry"]), float(trade["sl"]), trade.get("tp1"), float(trade["tp"])
    tp1 = float(tp1) if tp1 is not None else None
    risk = abs(entry - sl)
    market = ex.market(sym)

    last = float(ex.fetch_ticker(sym)["last"])
    if risk <= 0 or abs(last - entry) > STALE_RISK_FRACTION * risk:
        return _skipped(rec, f"stale: price {last} is far from the signal entry {entry}")
    if direction * (last - sl) <= 0 or (tp1 is not None and direction * (tp1 - last) <= 0):
        return _skipped(rec, "price is already beyond the stop or TP1")

    lev = max(1, int(trade.get("lev") or 1))
    max_lev = ((market.get("limits") or {}).get("leverage") or {}).get("max")
    if max_lev:
        lev = min(lev, int(max_lev))
    cs = float(market.get("contractSize") or 1.0)
    contracts = math.floor(margin * lev / (last * cs))
    min_c = float(((market.get("limits") or {}).get("amount") or {}).get("min") or 1.0)
    if contracts < max(1.0, min_c):
        need = max(1.0, min_c) * last * cs / lev
        return _skipped(rec, f"margin too small: 1 contract needs about {need:.2f} USDT at {lev}x")

    free = (ex.fetch_balance().get("USDT") or {}).get("free")
    if free is not None and float(free) < margin * 1.02:
        return _skipped(rec, f"not enough free testnet balance ({float(free):.2f} USDT)")

    ex.set_leverage(lev, sym)
    open_side, close_side = ("buy", "sell") if side == "long" else ("sell", "buy")
    order = ex.create_order(sym, "market", open_side, contracts, None, {})
    time.sleep(0.4)
    held = _position_contracts(ex, sym)
    for _ in range(2):
        if held is not None:
            break
        time.sleep(1.0)
        held = _position_contracts(ex, sym)
    if held is None:
        rec.update(status=STATUS_ERROR, note="could not read the position after the entry order: check the testnet account by hand")
        return {"kind": "error", "rec": copy.deepcopy(rec)}
    if not held:
        rec.update(status=STATUS_ERROR, note="entry order did not result in a position")
        return {"kind": "error", "rec": copy.deepcopy(rec)}
    fill = _entry_from_position(ex, sym) or order.get("average") or last
    rec.update(status=STATUS_OPEN, opened_ms=int(time.time() * 1000), lev=lev, contracts=held,
               margin_usdt=margin, entry_fill=float(fill), sl_current=sl, tp1_filled=False)

    # the stop first: without it the position is flattened immediately
    try:
        if direction * (float(fill) - sl) <= 0:
            raise RuntimeError("the fill is already beyond the stop")
        rec["sl_order_id"] = _place_stop(ex, sym, close_side, held, sl)
    except Exception as e:
        logger.error(f"[TESTNET] stop placement failed for {sym}: {e} - flattening", exc_info=True)
        try:
            _flatten(ex, sym, close_side, held)
        except Exception as e2:
            logger.error(f"[TESTNET] FLATTEN FAILED for {sym}: {e2}", exc_info=True)
        rec.update(status=STATUS_ERROR, note=f"no stop could be placed ({e}); position closed")
        return {"kind": "error", "rec": copy.deepcopy(rec)}

    tp1_c = int(held // 2) if tp1 is not None else 0
    try:
        if tp1_c >= 1:
            rec["tp1_order_id"] = _place_limit(ex, sym, close_side, tp1_c, tp1)
        rec["tp2_order_id"] = _place_limit(ex, sym, close_side, held - tp1_c, tp2)
        rec["tp1_contracts"] = tp1_c
    except Exception as e:
        # the position is protected by the stop; the model keeps managing it (flatten on model close)
        logger.error(f"[TESTNET] target placement failed for {sym}: {e}", exc_info=True)
        rec["note"] = f"targets not fully placed: {e}"
    return {"kind": "opened", "rec": copy.deepcopy(rec)}


def _emergency_flatten(ex, rec: Dict) -> None:
    """After an unexpected failure while opening: if a position exists on the exchange that the record does
    not manage, close it and drop its resting orders. Best effort, never raises."""
    try:
        sym = rec["symbol"]
        held = _position_contracts(ex, sym)
        if held:
            _flatten(ex, sym, "sell" if rec["side"] == "long" else "buy", held)
            rec["note"] = (rec.get("note") or "") + " | position closed after the failure"
        for oid, trig in ((rec.get("sl_order_id"), True), (rec.get("tp1_order_id"), False), (rec.get("tp2_order_id"), False)):
            _cancel(ex, sym, oid, trigger=trig)
    except Exception as e:
        logger.error(f"[TESTNET] emergency flatten failed: {e}", exc_info=True)


# ── manage ────────────────────────────────────────────────────────────
def _finish(ex, rec: Dict, reason: str) -> Dict:
    sym = rec["symbol"]
    _cancel(ex, sym, rec.get("sl_order_id"), trigger=True)
    _cancel(ex, sym, rec.get("tp1_order_id"))
    _cancel(ex, sym, rec.get("tp2_order_id"))
    _settle(ex, rec)
    rec["status"] = STATUS_CLOSED
    rec["closed_ms"] = int(time.time() * 1000)
    rec["result"] = reason if reason != "exchange" else _label_exit(rec)
    return {"kind": "closed", "rec": copy.deepcopy(rec)}


def _manage(ex, rec: Dict, model_trade: Optional[Dict], model_result: Optional[str]) -> Optional[Dict]:
    """Brings one open mirror in line with the model. Returns an event or None."""
    sym = rec["symbol"]
    close_side = "sell" if rec["side"] == "long" else "buy"
    held = _position_contracts(ex, sym)
    if held is None:
        return None                                   # could not read: try again next scan
    if held < 1e-9:                                   # the exchange closed it (stop / targets)
        return _finish(ex, rec, "exchange")
    if model_trade is None:                           # the bot closed its trade: do the same here
        try:
            _flatten(ex, sym, close_side, held)
        except Exception as e:
            logger.error(f"[TESTNET] flatten of {sym} failed: {e}", exc_info=True)
            return None
        time.sleep(0.4)
        return _finish(ex, rec, f"model_{model_result or 'closed'}")
    # TP1 filled on the exchange -> move the stop for what is left
    if not rec.get("tp1_filled") and rec.get("tp1_order_id") and held < rec["contracts"] - 1e-9:
        from signals import _tp1_moved_sl
        new_sl = float(_tp1_moved_sl(float(rec["entry_plan"]), float(rec["tp1"]), rec["side"]))
        # The bot was offline (or the scan late) and the price is already back beyond the moved stop: a stop there
        # would be on the wrong side of the market (rejected or fired at once, depending on the exchange). The model
        # rule is "the stop wins", so close what is left right now and cancel the old stop and the target.
        try:
            last = float(ex.fetch_ticker(sym)["last"])
        except Exception as e:
            last = None
            logger.info(f"[TESTNET] price of {sym} not read, placing the stop as usual: {e}")
        if last is not None and ((rec["side"] == "short" and last >= new_sl) or (rec["side"] == "long" and last <= new_sl)):
            try:
                _flatten(ex, sym, close_side, held)
            except Exception as e:
                logger.error(f"[TESTNET] closing {sym} beyond the moved stop failed: {e}", exc_info=True)
                rec["note"] = f"close beyond the moved stop failed: {e}"
                return None
            time.sleep(0.4)
            rec.update(sl_current=new_sl, tp1_filled=True,
                       note=f"price {last:g} was already beyond the moved stop {new_sl:g}: closed at market")
            return _finish(ex, rec, "sl_after_tp1")
        try:
            new_id = _place_stop(ex, sym, close_side, held, new_sl)
            _cancel(ex, sym, rec.get("sl_order_id"), trigger=True)
            rec.update(sl_order_id=new_id, sl_current=new_sl, tp1_filled=True)
            return {"kind": "tp1", "rec": copy.deepcopy(rec)}
        except Exception as e:
            logger.error(f"[TESTNET] could not move the stop of {sym}: {e}", exc_info=True)
            rec["note"] = f"stop move failed: {e}"
    return None


# ── one scan step (blocking) ──────────────────────────────────────────
def _sync_blocking(ticker: str, tf: str, snaps: Dict[str, Dict], enabled: bool, margin: float) -> List[Dict]:
    events: List[Dict] = []
    with _lock:
        recs = _load()
        if not enabled and not _open_records(ticker, tf):
            return events
        ex = _get_exchange()
        # 1) manage what is already open
        for rec in _open_records(ticker, tf):
            snap = snaps.get(rec["track"], {})
            trade = snap.get("trade")
            matching = trade if trade and trade.get("bar_opened_time") == rec.get("bar_opened_time") else None
            ev = _manage(ex, rec, matching, (snap.get("last_closed") or {}).get("result"))
            if ev:
                events.append(ev)
        # 2) open mirrors of new model trades
        if enabled:
            for track, snap in snaps.items():
                trade = snap.get("trade")
                if not trade:
                    continue
                k = _key(ticker, tf, track, trade.get("bar_opened_time"))
                if k in recs:
                    continue
                rec = {"key": k, "ticker": ticker, "tf": tf, "track": track, "side": trade["side"],
                       "symbol": _symbol(ticker), "bar_opened_time": trade.get("bar_opened_time"),
                       "entry_plan": trade["entry"], "sl": trade["sl"], "tp1": trade.get("tp1"), "tp2": trade["tp"],
                       "lev_plan": trade.get("lev"), "margin_usdt": margin, "created_ms": int(time.time() * 1000),
                       "status": STATUS_ERROR}
                recs[k] = rec
                blocked = schedule_block()
                if blocked:
                    events.append(_skipped(rec, blocked))
                    continue
                if any(r["ticker"] == ticker for r in _open_records()):
                    events.append(_skipped(rec, "another testnet position on this ticker is still open"))
                    continue
                try:
                    events.append(_open(ex, rec, trade, margin))
                except Exception as e:
                    logger.error(f"[TESTNET] opening {k} failed: {e}", exc_info=True)
                    rec.update(status=STATUS_ERROR, note=str(e)[:300])
                    _emergency_flatten(ex, rec)
                    events.append({"kind": "error", "rec": copy.deepcopy(rec)})
        if events:
            _save()
    return events


async def sync(ticker: str, tf: str, st: Dict) -> List[Dict]:
    """Called by the scanner once per ticker/timeframe. Never raises; returns events to announce."""
    try:
        margin = _cfg.testnet_pair_margin(ticker)
        enabled = bool(_cfg.TESTNET_TRADING_ENABLED) and margin > 0   # header switch ON and this pair has a margin (0 = not traded)
        with _lock:
            has_open = bool(_open_records(ticker, tf))
        if not (enabled or has_open) or not has_keys():
            return []
        snaps: Dict[str, Dict] = {}
        for track in _cfg.TRACKS:
            hist = st.get(f"{track}_trade_history") or []
            snaps[track] = {"trade": copy.deepcopy(st.get(f"{track}_active_trade")),
                            "last_closed": copy.deepcopy(hist[-1]) if hist else None}
        return await asyncio.to_thread(_sync_blocking, ticker, tf, snaps, enabled, float(margin))
    except Exception as e:
        logger.error(f"[TESTNET] sync {ticker} {tf} failed: {e}", exc_info=True)
        return []


# ── status / connection test ──────────────────────────────────────────
def _test_blocking() -> Dict:
    out: Dict[str, Any] = {"ok": False, "keys": has_keys()}
    if not has_keys():
        out["error"] = f"{ENV_KEY} / {ENV_SECRET} are not set in the container environment"
        return out
    try:
        with _lock:
            reset_client()
            ex = _get_exchange()
            out["endpoint"] = endpoint(ex)
            bal = ex.fetch_balance().get("USDT") or {}
            out["balance_usdt"] = {"free": bal.get("free"), "total": bal.get("total")}
            contracts = {}
            for t in _cfg.TICKERS:
                m = ex.market(_symbol(t))
                contracts[t] = {"contract_size": m.get("contractSize"),
                                "min_contracts": ((m.get("limits") or {}).get("amount") or {}).get("min"),
                                "max_leverage": ((m.get("limits") or {}).get("leverage") or {}).get("max")}
            out["contracts"] = contracts
            out["ok"] = True
    except Exception as e:
        out["error"] = str(e)[:400]
    return out


async def test_connection() -> Dict:
    return await asyncio.to_thread(_test_blocking)


def pair_settings() -> List[Dict]:
    """Margin per trade of every tracked pair (0 = not traded)."""
    return [{"ticker": t, "margin_usdt": _cfg.testnet_pair_margin(t)} for t in _cfg.TICKERS]


def status() -> Dict:
    return {
        "enabled": bool(_cfg.TESTNET_TRADING_ENABLED),
        "pairs": pair_settings(),
        "schedule": {"days": list(_cfg.TESTNET_DAYS), "skip_holidays": bool(_cfg.TESTNET_SKIP_HOLIDAYS),
                     "blocked_now": schedule_block()},
        "has_keys": has_keys(),
        "summary": summary(),
    }


def _live_check_blocking() -> List[Dict]:
    """For every open mirror: is the position really there and is the stop really on the exchange?
    None = could not be read. Reads only, places nothing."""
    with _lock:
        recs = [copy.deepcopy(r) for r in _open_records()]
        if not recs:
            return []
        ex = _get_exchange()
        out = []
        for r in recs:
            sym = r["symbol"]
            sl = r.get("sl_current")
            try:
                sl = float(ex.price_to_precision(sym, sl))      # shown the way the exchange holds it (tick size)
            except Exception:
                pass
            item = {"key": r["key"], "ticker": r["ticker"], "tf": r["tf"], "track": r["track"], "side": r["side"],
                    "contracts": r.get("contracts"), "sl": sl, "sl_order_id": r.get("sl_order_id"),
                    "held": None, "stop_on_exchange": None}
            try:
                item["held"] = _position_contracts(ex, sym)
            except Exception:
                pass
            try:
                ids = {str(o.get("id")) for o in (ex.fetch_open_orders(sym, None, None, {"trigger": True}) or [])}
                item["stop_on_exchange"] = bool(r.get("sl_order_id")) and str(r["sl_order_id"]) in ids
            except Exception as e:
                logger.info(f"[TESTNET] stop check {sym}: {e}")
            out.append(item)
        return out


async def live_check() -> List[Dict]:
    """Open mirrors with their real exchange state (Testnet tab, !testnet status). Never raises."""
    if not has_keys():
        return []
    try:
        return await asyncio.to_thread(_live_check_blocking)
    except Exception as e:
        logger.warning(f"[TESTNET] live check failed: {e}")
        return []
