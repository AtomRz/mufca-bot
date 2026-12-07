"""
Local candle database (candles.db) - a growing copy of the candles Gate gives us.

Why: Gate serves at most 10 000 candles back for ANY timeframe ("Candlestick too long
ago. Maximum 10000 points ago are allowed"), i.e. only ~7 days of 1m and ~14 months of
1h. Anything older is gone for good unless we keep it ourselves, so this module keeps
appending every closed bar for the bot's pairs. It is also what lets simulators run on
a fixed, ever-longer dataset without hitting the exchange.

What is stored: CLOSED bars only (a still-forming bar is never written), exactly as
ccxt returns them to the rest of the bot (same timestamps, same volume units), keyed by
market (futures / spot), ticker, timeframe and open time. Closed bars never change, so
a bar that is already stored is never overwritten.

Gaps: where the exchange skipped bars, or the bot was offline for longer than the
exchange's history window, the missing range is recorded in `gaps` instead of being
invented. A later import of Gate's monthly archives (download.gatedata.org) can fill them.

Funding rates of the USDT perpetuals live here too (table `funding`, see "funding history"
below): Gate serves them 100 settlements per request, so the history is paged once, stored
and topped up from then on.

This file is a separate SQLite database (not mufca.db): it is large and has its own
lifecycle, and it must not bloat the history backups.

SQL injection rules (same as storage.py): values are always bound parameters; market /
ticker / timeframe are validated against strict patterns before they touch the
database; no SQL text is ever built from data.
"""

import asyncio
import logging
import math
import os
import re
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import ccxt

import config as _cfg

logger = logging.getLogger(__name__)

DB_FILE = os.path.join(_cfg.DATA_DIR, "candles.db")

TF_MS: Dict[str, int] = {
    "1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000,
    "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000,
}
MARKETS = ("futures", "spot")
_TICKER_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,40}$")

# Gate refuses anything older than 10 000 points; stay a little inside the limit so a
# request made at the boundary does not get rejected.
MAX_DEPTH_BARS = 9_990
# Gate returns at most 999 bars per request (see signals._fetch_ohlcv_paginated).
PAGE_LIMIT = 999
_TOO_OLD_RETRIES = 5
# No Gate market is older than this; asking for older bars only returns nothing. A first run
# (e.g. 1d, where "10 000 bars back" would mean the year 1999) starts here at the earliest.
EARLIEST_MS = 1_514_764_800_000  # 2018-01-01 UTC
# Safety valve: how many consecutive windows with nothing in them we skip before giving up.
_EMPTY_WINDOWS_MAX = 60


class CandlesError(Exception):
    """A problem the caller can show to the user as-is."""


def _check_market(market: Any) -> str:
    if market not in MARKETS:
        raise CandlesError(f"Invalid market: {market!r}")
    return market


def _check_ticker(ticker: Any) -> str:
    if not isinstance(ticker, str) or not _TICKER_RE.match(ticker):
        raise CandlesError(f"Invalid ticker: {ticker!r}")
    return ticker


def _check_tf(tf: Any) -> str:
    if tf not in TF_MS:
        raise CandlesError(f"Invalid timeframe: {tf!r}")
    return tf


# ── connections (one per thread; WAL lets readers run while the collector writes) ──
_local = threading.local()
_init_lock = threading.Lock()
_initialized_path: Optional[str] = None


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_FILE, timeout=30, isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def _ensure_schema() -> None:
    global _initialized_path
    if _initialized_path == DB_FILE:
        return
    with _init_lock:
        if _initialized_path == DB_FILE:
            return
        os.makedirs(os.path.dirname(DB_FILE), exist_ok=True)
        conn = _connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """CREATE TABLE IF NOT EXISTS candles (
                       market TEXT NOT NULL,
                       ticker TEXT NOT NULL,
                       tf     TEXT NOT NULL,
                       ts     INTEGER NOT NULL,
                       o REAL NOT NULL, h REAL NOT NULL, l REAL NOT NULL,
                       c REAL NOT NULL, v REAL NOT NULL,
                       PRIMARY KEY (market, ticker, tf, ts)
                   ) WITHOUT ROWID"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS gaps (
                       market   TEXT NOT NULL,
                       ticker   TEXT NOT NULL,
                       tf       TEXT NOT NULL,
                       from_ts  INTEGER NOT NULL,
                       to_ts    INTEGER NOT NULL,
                       found_at INTEGER NOT NULL,
                       PRIMARY KEY (market, ticker, tf, from_ts)
                   ) WITHOUT ROWID"""
            )
            conn.execute(
                """CREATE TABLE IF NOT EXISTS funding (
                       ticker TEXT NOT NULL,
                       ts     INTEGER NOT NULL,
                       rate   REAL NOT NULL,
                       PRIMARY KEY (ticker, ts)
                   ) WITHOUT ROWID"""
            )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
        _initialized_path = DB_FILE


def _conn() -> sqlite3.Connection:
    _ensure_schema()
    conn = getattr(_local, "conn", None)
    if conn is None or getattr(_local, "path", None) != DB_FILE:
        conn = _connect()
        _local.conn = conn
        _local.path = DB_FILE
    return conn


# ── reading ───────────────────────────────────────────────────────────
def get_bars(
    market: str,
    ticker: str,
    tf: str,
    limit: Optional[int] = None,
    since_ms: Optional[int] = None,
    until_ms: Optional[int] = None,
) -> List[List[float]]:
    """Stored closed bars as ccxt-style rows [ts, open, high, low, close, volume],
    oldest first. `limit` keeps the NEWEST `limit` bars of the selection;
    since_ms / until_ms are inclusive open-time bounds."""
    _check_market(market)
    _check_ticker(ticker)
    _check_tf(tf)
    sql = "SELECT ts, o, h, l, c, v FROM candles WHERE market = ? AND ticker = ? AND tf = ?"
    params: List[Any] = [market, ticker, tf]
    if since_ms is not None:
        sql += " AND ts >= ?"
        params.append(int(since_ms))
    if until_ms is not None:
        sql += " AND ts <= ?"
        params.append(int(until_ms))
    sql += " ORDER BY ts DESC"
    if limit is not None:
        sql += " LIMIT ?"
        params.append(int(limit))
    rows = [list(r) for r in _conn().execute(sql, params)]
    rows.reverse()
    return rows


def bars_with_tail(exchange: ccxt.Exchange, ticker: str, tf: str, num_bars: int,
                   page_limit: int = 1000) -> Optional[List[List[float]]]:
    """The newest `num_bars` candles of a pair from the local database, completed with a short
    exchange request for whatever happened since the newest stored bar - the same shape an
    exchange fetch has (including the still-forming bar), but only the tail comes from the
    exchange. Blocking. None when the database cannot serve the request safely (collector
    disabled, other timeframe/pair, too little or holey history, exchange error): the caller
    then fetches from the exchange as before."""
    if not _cfg.CANDLES_ENABLED or tf not in _cfg.CANDLES_TIMEFRAMES:
        return None
    try:
        tf_ms = exchange.parse_timeframe(tf) * 1000
        market = "futures" if _cfg.MARKET_MODE == "futures" else "spot"
        stored = get_bars(market, ticker, tf, limit=num_bars)
        if not stored:
            return None
        # keep only the unbroken run that ends at the newest stored bar
        k = len(stored) - 1
        while k > 0 and stored[k][0] - stored[k - 1][0] == tf_ms:
            k -= 1
        stored = stored[k:]
        # an exchange fetch cannot return more than ~MAX_DEPTH_BARS either, so that is enough
        if len(stored) < min(num_bars, MAX_DEPTH_BARS):
            return None
        now_ms = exchange.milliseconds()
        since = stored[-1][0] + tf_ms
        tail: List[List[float]] = []
        while since <= now_ms // tf_ms * tf_ms:
            chunk = exchange.fetch_ohlcv(ticker, tf, since=since, limit=page_limit)
            if not chunk:
                break
            tail.extend(chunk)
            next_since = chunk[-1][0] + tf_ms
            if next_since <= since:
                break
            since = next_since
        merged = {int(b[0]): b for b in stored}
        for b in tail:
            merged[int(b[0])] = b
        return [merged[t] for t in sorted(merged)][-num_bars:]
    except Exception as e:
        logger.warning(f"[CANDLES] database read for {ticker} {tf} failed, using the exchange: {e}")
        return None


def coverage() -> List[Dict[str, Any]]:
    """One row per (market, ticker, tf): how many bars are stored, the first and last
    open time, and how many recorded gaps."""
    conn = _conn()
    gaps = {
        (m, t, f): n
        for m, t, f, n in conn.execute(
            "SELECT market, ticker, tf, COUNT(*) FROM gaps GROUP BY market, ticker, tf"
        )
    }
    out = []
    for m, t, f, n, first, last in conn.execute(
        "SELECT market, ticker, tf, COUNT(*), MIN(ts), MAX(ts) FROM candles "
        "GROUP BY market, ticker, tf ORDER BY market, ticker, tf"
    ):
        out.append({"market": m, "ticker": t, "tf": f, "bars": n,
                    "first_ts": first, "last_ts": last, "gaps": gaps.get((m, t, f), 0)})
    return out


def db_size_bytes() -> int:
    try:
        return sum(
            os.path.getsize(p) for p in (DB_FILE, DB_FILE + "-wal", DB_FILE + "-shm") if os.path.exists(p)
        )
    except OSError:
        return 0


# ── writing ───────────────────────────────────────────────────────────
def _clean_bar(bar: Any) -> Optional[Tuple[int, float, float, float, float, float]]:
    """One ccxt row -> (ts, o, h, l, c, v), or None if it is unusable."""
    try:
        ts, o, h, l, c, v = bar[:6]
        if ts is None:
            return None
        vals = [float(x) for x in (o, h, l, c, v)]
    except (TypeError, ValueError, IndexError):
        return None
    if any(math.isnan(x) or math.isinf(x) for x in vals):
        return None
    o, h, l, c, v = vals
    if h < l or v < 0 or min(o, h, l, c) <= 0:
        return None
    return int(ts), o, h, l, c, v


def _record_gap(conn: sqlite3.Connection, market: str, ticker: str, tf: str,
                from_ts: int, to_ts: int, now_ms: int) -> None:
    if to_ts < from_ts:
        return
    conn.execute(
        "INSERT OR IGNORE INTO gaps (market, ticker, tf, from_ts, to_ts, found_at) VALUES (?, ?, ?, ?, ?, ?)",
        (market, ticker, tf, from_ts, to_ts, now_ms),
    )
    logger.warning(
        f"[CANDLES] gap {ticker} {tf}: {(to_ts - from_ts) // TF_MS[tf] + 1} bar(s) missing "
        f"(open times {from_ts}..{to_ts})"
    )


def topup(exchange: ccxt.Exchange, market: str, ticker: str, tf: str) -> int:
    """Brings one (market, ticker, tf) up to date: fetches every closed bar after the
    newest stored one (or, on the first run, as far back as the exchange allows) and
    stores it. Blocking - call it from a worker thread. Returns the number of NEW bars.

    Raises on exchange errors so the caller decides what to do; a partial run keeps
    what it already stored, and the next run continues from there."""
    _check_market(market)
    _check_ticker(ticker)
    _check_tf(tf)
    tf_ms = TF_MS[tf]
    now_ms = int(exchange.milliseconds())
    conn = _conn()

    last = conn.execute(
        "SELECT MAX(ts) FROM candles WHERE market = ? AND ticker = ? AND tf = ?",
        (market, ticker, tf),
    ).fetchone()[0]
    oldest_allowed = (now_ms // tf_ms - MAX_DEPTH_BARS) * tf_ms
    newest_closed = (now_ms // tf_ms - 1) * tf_ms  # open time of the last bar that has closed

    if last is None:
        since = max(oldest_allowed, (EARLIEST_MS // tf_ms) * tf_ms)
    else:
        since = last + tf_ms
        if since < oldest_allowed:
            # offline longer than the exchange remembers - what is in between is lost
            _record_gap(conn, market, ticker, tf, since, oldest_allowed - tf_ms, now_ms)
            since = oldest_allowed
    if since > newest_closed:
        return 0

    inserted = 0
    prev = last
    retries = 0
    empty_windows = 0
    window_ms = PAGE_LIMIT * tf_ms
    while since <= newest_closed:
        try:
            chunk = exchange.fetch_ohlcv(ticker, tf, since=since, limit=PAGE_LIMIT)
        except ccxt.BaseError as e:
            if "too long ago" in str(e).lower() and retries < _TOO_OLD_RETRIES:
                retries += 1
                since += 20 * tf_ms  # our estimate of the window edge was a bit off
                continue
            if (isinstance(e, ccxt.BadRequest) and prev is None
                    and empty_windows < _EMPTY_WINDOWS_MAX and since + window_ms <= newest_closed):
                # nothing stored yet and the exchange rejects this start (e.g. before the
                # contract was listed): move the start forward instead of giving up
                empty_windows += 1
                since += window_ms
                continue
            raise
        if not chunk:
            # Nothing in this window. If there is still time ahead of it, the market simply
            # did not exist yet (first run) or the exchange has a hole longer than one
            # window: skip ahead. Otherwise we are caught up.
            if since + window_ms <= newest_closed and empty_windows < _EMPTY_WINDOWS_MAX:
                empty_windows += 1
                since += window_ms
                continue
            break
        empty_windows = 0
        rows = []
        for bar in chunk:
            row = _clean_bar(bar)
            if row is not None and since <= row[0] <= newest_closed:
                rows.append(row)
        rows.sort(key=lambda r: r[0])
        if rows:
            conn.execute("BEGIN IMMEDIATE")
            try:
                for r in rows:
                    if prev is not None and r[0] - prev > tf_ms:
                        _record_gap(conn, market, ticker, tf, prev + tf_ms, r[0] - tf_ms, now_ms)
                    prev = r[0] if prev is None else max(prev, r[0])
                before = conn.total_changes
                conn.executemany(
                    "INSERT OR IGNORE INTO candles (market, ticker, tf, ts, o, h, l, c, v) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(market, ticker, tf) + r for r in rows],
                )
                inserted += conn.total_changes - before
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        next_since = int(chunk[-1][0]) + tf_ms
        if next_since <= since:
            break  # no forward progress - exchange quirk, stop rather than loop forever
        since = next_since
    return inserted


# ── funding history ───────────────────────────────────────────────────
# Gate's /futures/{settle}/funding_rate returns 100 settlements per request (a larger `limit` is
# ignored), so the history is paged backwards (`until`). Settlements never change once published, so
# a stored one is never rewritten. Used by the TA tab's funding strip and by the collector below.
FUNDING_PAGE = 100            # settlements per request
FUNDING_MAX_PAGES = 12        # one pull reaches back at most ~1200 settlements (8h interval: ~400 days)
FUNDING_REFRESH_S = 900       # a pair is topped up at most this often (settlements come every 1-8h)
FUNDING_RETRY_S = 60          # ... or this soon after a failed attempt
_funding_lock = threading.Lock()   # one pull at a time: the TA tab and the collector never page the same pair twice
_funding_next: Dict[str, float] = {}


def funding_load(ticker: str) -> List[Tuple[int, float]]:
    """Every stored settlement of `ticker` as [(unix seconds, rate as a fraction)], oldest first."""
    _check_ticker(ticker)
    rows = _conn().execute("SELECT ts, rate FROM funding WHERE ticker = ? ORDER BY ts", (ticker,)).fetchall()
    return [(int(t), float(r)) for t, r in rows]


def funding_save(ticker: str, rows: List[Tuple[int, float]]) -> int:
    """Stores settlements ([(unix seconds, rate)]); ones already stored are left alone. Returns the number of NEW rows."""
    _check_ticker(ticker)
    clean = [(ticker, int(t), float(r)) for t, r in rows if math.isfinite(r)]
    if not clean:
        return 0
    conn = _conn()
    before = conn.execute("SELECT COUNT(*) FROM funding WHERE ticker = ?", (ticker,)).fetchone()[0]
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.executemany("INSERT OR IGNORE INTO funding (ticker, ts, rate) VALUES (?, ?, ?)", clean)
        conn.execute("COMMIT")
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        raise
    return conn.execute("SELECT COUNT(*) FROM funding WHERE ticker = ?", (ticker,)).fetchone()[0] - before


def funding_coverage() -> List[Dict[str, Any]]:
    """Per pair: how many settlements are stored and from / to when (unix seconds)."""
    rows = _conn().execute("SELECT ticker, COUNT(*), MIN(ts), MAX(ts) FROM funding GROUP BY ticker ORDER BY ticker").fetchall()
    return [{"ticker": t, "rows": int(n), "first": int(a), "last": int(b)} for t, n, a, b in rows]


def pull_funding_pages(fetch, have: Dict[int, float], max_pages: int = FUNDING_MAX_PAGES,
                       page_size: int = FUNDING_PAGE) -> Tuple[int, bool]:
    """Pages BACKWARDS through the exchange's funding history, merging into `have` ({unix seconds: rate}).
    `fetch(limit, until_ms)` returns one page as ccxt funding-rate-history rows (until_ms=None = the newest page).
    Stops on an empty page, on a page that reaches settlements we already have (everything older is
    then already known, so a routine top-up costs one request), or after `max_pages`.
    Returns (settlements added, whether it reached known data or the start of the history). Exceptions from
    `fetch` propagate; whatever was merged before stays in `have`."""
    added = 0
    until_ms: Optional[int] = None
    for _ in range(max(1, max_pages)):
        page = fetch(page_size, until_ms) or []
        valid = fresh = 0
        oldest_ms: Optional[int] = None
        for r in page:
            ts, rate = r.get("timestamp"), r.get("fundingRate")
            if ts is None or rate is None:
                continue
            ts = int(ts)
            valid += 1
            oldest_ms = ts if oldest_ms is None else min(oldest_ms, ts)
            if ts // 1000 not in have:
                have[ts // 1000] = float(rate)
                fresh += 1
        added += fresh
        if valid == 0 or fresh < valid:
            return added, True
        until_ms = (oldest_ms or 0) - 1
    return added, False


def topup_funding(exchange: ccxt.Exchange, ticker: str, force: bool = False) -> int:
    """Brings the stored funding history of `ticker` up to date: pages back from the newest settlement until it
    meets what is already stored (the first run goes as far back as FUNDING_MAX_PAGES allows) and stores the new
    rows. Throttled per pair (FUNDING_REFRESH_S, FUNDING_RETRY_S after a failure), so the collector and every TA
    refresh may call it freely. Blocking - call it from a worker thread. Returns the number of NEW rows.

    Nothing is stored when a pull fails half-way: pages arrive newest first, so a partial save could leave a hole
    between old and new rows that no later top-up would look at again. The next attempt simply repeats it."""
    _check_ticker(ticker)
    from derivatives import _to_swap_symbol  # lazy: derivatives imports this package's config / exchange stack
    with _funding_lock:
        now = time.time()
        if not force and now < _funding_next.get(ticker, 0.0):
            return 0
        swap = _to_swap_symbol(ticker)
        have: Dict[int, float] = dict(funding_load(ticker))

        def fetch(limit: int, until_ms: Optional[int]):
            params = {} if until_ms is None else {"until": until_ms}
            return exchange.fetch_funding_rate_history(swap, None, limit, params)

        known = set(have)
        try:
            pull_funding_pages(fetch, have)
        except Exception:
            _funding_next[ticker] = now + FUNDING_RETRY_S
            raise
        added = funding_save(ticker, [(t, r) for t, r in have.items() if t not in known])
        _funding_next[ticker] = now + FUNDING_REFRESH_S
        return added


# ── the background collector ──────────────────────────────────────────
def _make_exchange() -> ccxt.Exchange:
    # the collector gets its own client, so it never competes with the scanner's
    # rate-limit bookkeeping; options mirror the scanner's (see bot.ensure_engine_started)
    if _cfg.MARKET_MODE == "futures":
        return ccxt.gate({"enableRateLimit": True, "options": {"defaultType": "swap"}})
    return ccxt.gate({"enableRateLimit": True})


async def collect_once(exchange: ccxt.Exchange) -> Dict[str, int]:
    """One pass over every pair x timeframe. A failure on one never stops the others."""
    market = "futures" if _cfg.MARKET_MODE == "futures" else "spot"
    added: Dict[str, int] = {}
    failed = total = 0
    for ticker in list(_cfg.TICKERS):
        for tf in _cfg.CANDLES_TIMEFRAMES:
            total += 1
            try:
                n = await asyncio.to_thread(topup, exchange, market, ticker, tf)
            except asyncio.CancelledError:
                raise
            except ccxt.RateLimitExceeded:
                logger.warning(f"[CANDLES] rate limit on {ticker} {tf}, will retry next cycle")
                failed += 1
                continue
            except Exception as e:
                logger.warning(f"[CANDLES] {ticker} {tf}: {e}")
                failed += 1
                continue
            if n:
                added[f"{ticker} {tf}"] = n
    _last_cycle["failed"], _last_cycle["total"] = failed, total
    # funding rates ride along (not counted in failed / total: they must not trip the stall alert)
    for ticker in list(_cfg.TICKERS):
        try:
            n = await asyncio.to_thread(topup_funding, exchange, ticker)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.warning(f"[CANDLES] funding {ticker}: {e}")
            continue
        if n:
            added[f"{ticker} funding"] = n
    return added


_last_cycle: Dict[str, int] = {"failed": 0, "total": 0}


def _gap_count() -> int:
    return _conn().execute("SELECT COUNT(*) FROM gaps").fetchone()[0]


async def run_collector(on_alert=None) -> None:
    """Endless loop: collect, sleep, repeat. Started once from bot.ensure_engine_started.

    `on_alert(kind, **data)` (optional coroutine function) is told about problems worth a
    notification: "collector_stalled" (3 cycles in a row where nothing could be collected;
    once per streak) and "candle_gaps" (new gaps recorded; at most once an hour)."""
    if not _cfg.CANDLES_ENABLED:
        logger.info("[CANDLES] collector disabled in config")
        return
    try:
        exchange = _make_exchange()
    except Exception as e:
        logger.error(f"[CANDLES] could not create the exchange client - collector NOT started: {e}", exc_info=True)
        return
    first = True
    bad_streak = 0
    gaps_seen: Optional[int] = None
    last_gap_alert = 0.0

    async def alert(kind: str, **data) -> None:
        if on_alert is not None:
            try:
                await on_alert(kind, **data)
            except Exception as e:
                logger.warning(f"[CANDLES] alert hook failed: {e}")

    while True:
        try:
            added = await collect_once(exchange)
            if _last_cycle["total"] and _last_cycle["failed"] >= _last_cycle["total"]:
                bad_streak += 1
            else:
                bad_streak = 0
            if bad_streak == 3:
                await alert("collector_stalled", failed=_last_cycle["failed"], total=_last_cycle["total"],
                            cycle_minutes=max(1, int(_cfg.CANDLES_CYCLE_SECONDS) // 60))
            gaps_now = await asyncio.to_thread(_gap_count)
            if gaps_seen is not None and gaps_now > gaps_seen and time.time() - last_gap_alert > 3600:
                last_gap_alert = time.time()
                await alert("candle_gaps", new_gaps=gaps_now - gaps_seen, total_gaps=gaps_now)
            gaps_seen = gaps_now
            if added and (first or sum(added.values()) >= 50):
                logger.info("[CANDLES] stored: " + ", ".join(f"{k} +{v}" for k, v in added.items()))
            first = False
        except asyncio.CancelledError:
            raise
        except Exception as e:
            logger.error(f"[CANDLES] collector cycle failed: {e}", exc_info=True)
            bad_streak += 1
            if bad_streak == 3:
                await alert("collector_stalled", failed=1, total=1, cycle_minutes=max(1, int(_cfg.CANDLES_CYCLE_SECONDS) // 60))
        await asyncio.sleep(max(60, int(_cfg.CANDLES_CYCLE_SECONDS)))
