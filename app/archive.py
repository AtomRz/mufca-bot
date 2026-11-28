"""
Importer for Gate's public monthly candle archives (download.gatedata.org).

Gate's API serves only the last 10 000 candles per timeframe (see candles.py), but the
exchange also publishes one gzip-ed CSV per market / timeframe / month:

    https://download.gatedata.org/{futures_usdt|spot}/candlesticks_{tf}/{YYYYMM}/{BASE_QUOTE}-{YYYYMM}.csv.gz

This module pulls those files into candles.db, so simulators can use years of history
instead of days. It is deliberately paranoid, because wrong history silently corrupts
every simulation built on it:

  * Nothing is trusted blindly. Before a series is imported, its archive bars are compared
    with the bars the API gave us (aggregated to 1h when the series itself has no overlap,
    e.g. 1m). Prices must match; the volume column and unit are *calibrated* on that overlap
    (futures archives count contracts, spot ones may carry quote volume) and the series is
    refused if no column/scale reproduces the API volume.
  * A series whose newest files have no overlap with API data is NOT imported ("unverified").
  * Existing rows are never overwritten (INSERT OR IGNORE): the API collector stays the
    authority; the archive only fills what is older.
  * The current (incomplete) month is never imported; the collector covers recent bars.
  * Every file is recorded in an `imports` table, so a re-run only fetches what is missing.
  * Only parameterized SQL, strictly validated names, a size cap on downloads.
"""
import asyncio
import csv
import gzip
import io
import logging
import math
import re
import statistics
import sqlite3
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import candles as _c

logger = logging.getLogger(__name__)

BASE_URL = "https://download.gatedata.org"
_BIZ = {"futures": "futures_usdt", "spot": "spot"}
# Archive months that cannot exist: Gate started publishing data in 2018.
FIRST_MONTH = (2018, 1)
MAX_DOWNLOAD_BYTES = 200 * 1024 * 1024
_DOWNLOAD_TIMEOUT = 60
_RETRY_ABSENT_AFTER_S = 7 * 86400   # a month that was not published yet may appear later
_PRICE_TOLERANCE = 0.005            # 0.5 %: archive and API prices differ by ~0.05-0.1 % (observed), a wrong
                                    # unit/column/market differs by far more; time shifts are checked separately
_MIN_COMPARED_BARS = 20
_MIN_MATCH_SHARE = 0.98
_VOLUME_SPREAD = 0.05               # volume ratios must agree within 5 % of their median

# Column order used when a file has no header row (Gate's documented layouts).
_DEFAULT_LAYOUTS: Dict[str, List[str]] = {
    "futures": ["timestamp", "volume", "close", "high", "low", "open"],
    "spot": ["timestamp", "volume", "close", "high", "low", "open", "base_volume"],
}
_NAME_ALIASES = {
    "timestamp": "timestamp", "time": "timestamp", "ts": "timestamp", "open_time": "timestamp",
    "open": "open", "o": "open", "high": "high", "h": "high", "low": "low", "l": "low",
    "close": "close", "c": "close",
}
_SYMBOL_RE = re.compile(r"^[A-Z0-9]{1,20}_[A-Z0-9]{1,20}$")


class ArchiveError(Exception):
    """A problem the caller can show to the user as-is."""


# ── names / urls ────────────────────────────────────────────────────────
def archive_symbol(ticker: str) -> str:
    """'BTC/USDT' (or 'BTC/USDT:USDT') -> 'BTC_USDT'."""
    _c._check_ticker(ticker)
    base, _, rest = ticker.partition("/")
    quote = rest.split(":")[0]
    sym = f"{base}_{quote}".upper()
    if not _SYMBOL_RE.match(sym):
        raise ArchiveError(f"Cannot build an archive symbol from {ticker!r}")
    return sym


def archive_url(market: str, ticker: str, tf: str, year: int, month: int) -> str:
    _c._check_market(market)
    _c._check_tf(tf)
    if not (2000 <= int(year) <= 2100 and 1 <= int(month) <= 12):
        raise ArchiveError(f"Invalid month: {year}-{month}")
    ym = f"{int(year):04d}{int(month):02d}"
    sym = archive_symbol(ticker)
    return f"{BASE_URL}/{_BIZ[market]}/candlesticks_{tf}/{ym}/{sym}-{ym}.csv.gz"


def months_to_import(now: Optional[datetime] = None) -> List[Tuple[int, int]]:
    """Every complete month from 2018-01 up to the one before the current one, NEWEST FIRST
    (newest first, because that is where the verification overlap with the API is)."""
    now = now or datetime.now(timezone.utc)
    y, m = now.year, now.month
    out = []
    m -= 1
    if m == 0:
        y, m = y - 1, 12
    while (y, m) >= FIRST_MONTH:
        out.append((y, m))
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    return out


# ── bookkeeping table ───────────────────────────────────────────────────
def _ensure_tables() -> sqlite3.Connection:
    conn = _c._conn()
    conn.execute(
        """CREATE TABLE IF NOT EXISTS imports (
               market TEXT NOT NULL, ticker TEXT NOT NULL, tf TEXT NOT NULL, month TEXT NOT NULL,
               status TEXT NOT NULL, rows INTEGER NOT NULL DEFAULT 0, new_rows INTEGER NOT NULL DEFAULT 0,
               note TEXT, at INTEGER NOT NULL,
               PRIMARY KEY (market, ticker, tf, month)
           ) WITHOUT ROWID"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS import_calibration (
               market TEXT NOT NULL, ticker TEXT NOT NULL, tf TEXT NOT NULL,
               layout TEXT NOT NULL, vol_col INTEGER NOT NULL, vol_scale REAL NOT NULL,
               compared INTEGER NOT NULL, at INTEGER NOT NULL,
               PRIMARY KEY (market, ticker, tf)
           ) WITHOUT ROWID"""
    )
    return conn


def _set_status(conn, market, ticker, tf, month, status, rows=0, new_rows=0, note=None) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO imports (market, ticker, tf, month, status, rows, new_rows, note, at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (market, ticker, tf, month, status, rows, new_rows, (note or "")[:700], int(time.time())),
    )


def import_status(market: Optional[str] = None) -> List[Dict[str, Any]]:
    """Per series: months imported / absent / unverified / failed and rows added."""
    conn = _ensure_tables()
    sql = ("SELECT market, ticker, tf, status, COUNT(*), COALESCE(SUM(new_rows), 0), MIN(month), MAX(month), "
           "(SELECT i2.note FROM imports i2 WHERE i2.market = imports.market AND i2.ticker = imports.ticker "
           "AND i2.tf = imports.tf AND i2.status = imports.status AND i2.note <> '' ORDER BY i2.at DESC LIMIT 1) "
           "FROM imports")
    params: List[Any] = []
    if market:
        sql += " WHERE market = ?"
        params.append(_c._check_market(market))
    sql += " GROUP BY market, ticker, tf, status ORDER BY market, ticker, tf, status"
    return [{"market": m, "ticker": t, "tf": f, "status": s, "months": n, "new_rows": nr,
             "first_month": a, "last_month": b, "note": note}
            for m, t, f, s, n, nr, a, b, note in conn.execute(sql, params)]


# ── download + parse ────────────────────────────────────────────────────
def _download(url: str) -> Optional[bytes]:
    """Raw gzip bytes, or None when the file does not exist (404/403/410 on a missing key)."""
    req = urllib.request.Request(url, headers={"User-Agent": "mufca-bot/candle-archive"})
    try:
        with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT) as resp:
            data = resp.read(MAX_DOWNLOAD_BYTES + 1)
    except urllib.error.HTTPError as e:
        if e.code in (404, 403, 410):
            return None
        raise ArchiveError(f"HTTP {e.code} for {url}")
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise ArchiveError(f"download failed ({e}) for {url}")
    if len(data) > MAX_DOWNLOAD_BYTES:
        raise ArchiveError(f"file larger than {MAX_DOWNLOAD_BYTES // 1_048_576} MB, refusing: {url}")
    return data


def _to_float(x: str) -> Optional[float]:
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return None if (math.isnan(v) or math.isinf(v)) else v


def parse_csv_gz(raw: bytes, market: str) -> Tuple[str, List[List[Optional[float]]]]:
    """-> (layout name, rows) where every row is a list of floats in the file's own column
    order and `layout` is a comma-separated column-name list (from the header, or the
    documented default for the market when the file has no header)."""
    try:
        text = gzip.decompress(raw).decode("utf-8", errors="replace")
    except (OSError, EOFError) as e:
        raise ArchiveError(f"not a valid gzip file: {e}")
    reader = csv.reader(io.StringIO(text))
    rows: List[List[Optional[float]]] = []
    layout: Optional[List[str]] = None
    for i, rec in enumerate(reader):
        if not rec:
            continue
        first = rec[0].strip()
        if i == 0 and _to_float(first) is None:       # a header row
            layout = [_NAME_ALIASES.get(h.strip().lower(), h.strip().lower()) for h in rec]
            continue
        vals = [_to_float(x) for x in rec]
        if vals[0] is None:
            continue
        rows.append(vals)
    if layout is None:
        layout = list(_DEFAULT_LAYOUTS[market])
    return ",".join(layout), rows


def _bar_from_row(layout: List[str], row: List[Optional[float]], vol_col: int) -> Optional[Tuple[int, float, float, float, float, float]]:
    """(ts_ms, o, h, l, c, raw_volume) for one parsed row, or None if unusable."""
    try:
        idx = {name: layout.index(name) for name in ("timestamp", "open", "high", "low", "close")}
        ts = row[idx["timestamp"]]
        o, h, l, c = (row[idx[k]] for k in ("open", "high", "low", "close"))
        v = row[vol_col]
    except (ValueError, IndexError):
        return None
    if None in (ts, o, h, l, c, v):
        return None
    ts = int(ts)
    if ts < 100_000_000_000:        # seconds -> milliseconds
        ts *= 1000
    return ts, o, h, l, c, v


def _volume_candidates(layout: List[str]) -> List[int]:
    """Columns that could hold the volume: everything that is not a time or a price."""
    skip = {"timestamp", "open", "high", "low", "close"}
    return [i for i, n in enumerate(layout) if n not in skip]


# ── verification against the API data already stored ───────────────────
def _aggregate(bars: List[Tuple[int, float, float, float, float, float]], tf_ms: int, target_ms: int):
    """Groups small bars into complete `target_ms` buckets (only buckets with every bar)."""
    need = target_ms // tf_ms
    buckets: Dict[int, List[Tuple[int, float, float, float, float, float]]] = {}
    for b in bars:
        buckets.setdefault(b[0] // target_ms * target_ms, []).append(b)
    out = {}
    for ts, grp in buckets.items():
        if len(grp) != need:
            continue
        grp.sort(key=lambda r: r[0])
        out[ts] = (grp[0][1], max(r[2] for r in grp), min(r[3] for r in grp), grp[-1][4], sum(r[5] for r in grp))
    return out


def _close(a: float, b: float) -> bool:
    return abs(a - b) <= _PRICE_TOLERANCE * max(abs(a), abs(b), 1e-12)


def _score_layout(conn, market, ticker, tf, layout: List[str], rows, vol_col: int):
    """How well one column assignment reproduces the stored API bars.
    -> (compared, ok_bars, agg, db, common) or None when there is no overlap."""
    tf_ms = _c.TF_MS[tf]
    target = "1h" if tf == "1m" else tf
    target_ms = _c.TF_MS[target]
    bars = [b for b in (_bar_from_row(layout, r, vol_col) for r in rows) if b]
    if not bars:
        return None
    agg = _aggregate(bars, tf_ms, target_ms) if target_ms != tf_ms else {b[0]: b[1:] for b in bars}
    if not agg:
        return None
    lo, hi = min(agg), max(agg)
    db = {ts: (o, h, l, c, v) for ts, o, h, l, c, v in conn.execute(
        "SELECT ts, o, h, l, c, v FROM candles WHERE market = ? AND ticker = ? AND tf = ? AND ts BETWEEN ? AND ?",
        (market, ticker, target, lo, hi))}
    common = sorted(set(agg) & set(db))
    if len(common) < _MIN_COMPARED_BARS:
        return None
    ok = sum(1 for ts in common if all(_close(agg[ts][i], db[ts][i]) for i in range(4)))
    return len(common), ok, agg, db, common


def _diagnose(sc, tf: str) -> str:
    """Short evidence for a refused file: per-field match, time shift, which days match, samples."""
    _, _, agg, db, common = sc
    step = _c.TF_MS["1h" if tf == "1m" else tf]
    field = "".join(
        f"{n}={sum(1 for ts in common if _close(agg[ts][i], db[ts][i])) * 100 // len(common)}% "
        for i, n in enumerate("ohlc"))
    shifts = []
    for k in (-1, 1):
        both = [ts for ts in common if (ts + k * step) in agg]
        if both:
            shifts.append(f"shift{k:+d}={sum(1 for ts in both if all(_close(agg[ts + k * step][i], db[ts][i]) for i in range(4))) * 100 // len(both)}%")
    days = sorted({datetime.fromtimestamp(ts / 1000, tz=timezone.utc).day for ts in common
                   if all(_close(agg[ts][i], db[ts][i]) for i in range(4))})
    bad = next((ts for ts in common if not all(_close(agg[ts][i], db[ts][i]) for i in range(4))), None)
    sample = ""
    if bad is not None:
        f = lambda r: "/".join(f"{x:.6g}" for x in r[:4])
        sample = f" first bad {datetime.fromtimestamp(bad / 1000, tz=timezone.utc):%d %H:%M}: file {f(agg[bad])} api {f(db[bad])}."
    return f"fields {field}{' '.join(shifts)}; matching days {days[:12]}.{sample}"


def _price_permutations(layout: List[str], rows) -> List[List[str]]:
    """Column-name assignments to try. The documented layout comes first; if the file's
    columns are ordered differently (it has happened: open/close swapped), every way of
    giving open/high/low/close to the price-like columns is tried as well."""
    out = [list(layout)]
    ts_i = layout.index("timestamp") if "timestamp" in layout else 0
    ncols = max((len(r) for r in rows[:50]), default=0)
    medians = []
    for i in range(ncols):
        vals = [r[i] for r in rows[:2000] if i < len(r) and r[i] is not None]
        medians.append(statistics.median(vals) if vals else None)
    ref = medians[layout.index("close")] if "close" in layout and layout.index("close") < len(medians) else None
    if not ref or ref <= 0:
        return out
    price_cols = [i for i in range(ncols) if i != ts_i and medians[i] is not None and 0.8 * ref <= medians[i] <= 1.2 * ref]
    if len(price_cols) != 4:
        return out
    import itertools
    for perm in itertools.permutations(("open", "high", "low", "close")):
        cand = [f"col{i}" for i in range(ncols)]
        cand[ts_i] = "timestamp"
        for col, name in zip(price_cols, perm):
            cand[col] = name
        if cand != list(layout) and len(cand) == len(layout):
            out.append(cand)
    return out


def calibrate(market: str, ticker: str, tf: str, layout_str: str,
              rows: List[List[Optional[float]]]) -> Optional[Dict[str, Any]]:
    """Compares one archive month with the API bars in candles.db. Returns
    {'layout', 'vol_col', 'vol_scale', 'compared'} when prices match and some volume column x
    a constant scale reproduces the API volume; None when there is no overlap; raises
    ArchiveError (with the per-field evidence) when the file contradicts the API data."""
    conn = _c._conn()
    layout0 = layout_str.split(",")
    best_price = None            # (ok_share, layout, scored)
    for layout in _price_permutations(layout0, rows):
        vcands = _volume_candidates(layout)
        if not vcands:
            continue
        sc = _score_layout(conn, market, ticker, tf, layout, rows, vcands[0])
        if sc is None:
            return None            # no usable overlap
        share = sc[1] / sc[0]
        if best_price is None or share > best_price[0]:
            best_price = (share, layout, sc)
        if share >= _MIN_MATCH_SHARE:
            break
    if best_price is None:
        raise ArchiveError("file has no usable columns")
    share, layout, sc = best_price
    if share < _MIN_MATCH_SHARE:
        raise ArchiveError(
            f"prices differ from the API data (best column order matched {sc[1]}/{sc[0]} bars, layout "
            f"`{','.join(layout)}`) — the file does not describe the same market. {_diagnose(sc, tf)}")
    _, _, agg0, db0, common0 = sc
    step = _c.TF_MS["1h" if tf == "1m" else tf]
    for k in (-1, 1):
        both = [ts for ts in common0 if (ts + k * step) in agg0]
        if both:
            sh = sum(1 for ts in both if all(_close(agg0[ts + k * step][i], db0[ts][i]) for i in range(4))) / len(both)
            if sh >= share:
                raise ArchiveError(f"the file looks shifted by {k:+d} bar(s) against the API data — refusing to import it")
    off = statistics.median((agg0[ts][3] / db0[ts][3] - 1) * 100 for ts in common0)
    logger.info(f"[ARCHIVE] {ticker} {tf}: {sc[1]}/{sc[0]} bars within {_PRICE_TOLERANCE * 100:.1f}%, "
                f"median close offset vs API {off:+.3f}%")
    best: Optional[Dict[str, Any]] = None
    for vol_col in _volume_candidates(layout):
        scv = _score_layout(conn, market, ticker, tf, layout, rows, vol_col)
        if scv is None:
            continue
        _, _, agg, db, common = scv
        ratios = [db[ts][4] / agg[ts][4] for ts in common if agg[ts][4] > 0 and db[ts][4] > 0]
        if len(ratios) < _MIN_COMPARED_BARS:
            continue
        med = statistics.median(ratios)
        spread = sum(1 for r in ratios if abs(r / med - 1) <= _VOLUME_SPREAD) / len(ratios)
        if spread < _MIN_MATCH_SHARE:
            continue
        cand = {"layout": ",".join(layout), "vol_col": vol_col, "vol_scale": med,
                "compared": len(common), "_dist": abs(math.log(med))}
        if best is None or cand["_dist"] < best["_dist"]:
            best = cand
    if best is None:
        info = []
        for vc in _volume_candidates(layout):
            scv = _score_layout(conn, market, ticker, tf, layout, rows, vc)
            if scv:
                _, _, agg, db, common = scv
                rr = sorted(db[ts][4] / agg[ts][4] for ts in common if agg[ts][4] > 0 and db[ts][4] > 0)
                if rr:
                    info.append(f"col{vc}: api/file volume ratio p10={rr[len(rr) // 10]:.4g} median={rr[len(rr) // 2]:.4g} p90={rr[len(rr) * 9 // 10]:.4g}")
        raise ArchiveError("prices match, but no volume column of the file reproduces the API volume — refusing to import it. "
                           + "; ".join(info))
    best.pop("_dist")
    return best


# ── import one series ──────────────────────────────────────────────────
def import_series(
    market: str, ticker: str, tf: str,
    fetch: Callable[[str], Optional[bytes]] = _download,
    progress: Optional[Callable[[str], None]] = None,
    stop: Optional[threading.Event] = None,
    months: Optional[List[Tuple[int, int]]] = None,
) -> Dict[str, Any]:
    """Imports every missing complete month of one (market, ticker, tf), newest first.
    Blocking - run in a worker thread. Returns counters."""
    _c._check_market(market)
    _c._check_ticker(ticker)
    _c._check_tf(tf)
    conn = _ensure_tables()
    tf_ms = _c.TF_MS[tf]
    res = {"files": 0, "new_rows": 0, "absent": 0, "unverified": 0, "failed": 0, "skipped": 0, "scale": None}
    cal_row = conn.execute(
        "SELECT layout, vol_col, vol_scale FROM import_calibration WHERE market = ? AND ticker = ? AND tf = ?",
        (market, ticker, tf)).fetchone()
    cal = {"layout": cal_row[0], "vol_col": cal_row[1], "vol_scale": cal_row[2]} if cal_row else None
    now_s = int(time.time())

    for year, month in (months if months is not None else months_to_import()):
        if stop is not None and stop.is_set():
            break
        ym = f"{year:04d}{month:02d}"
        prev = conn.execute(
            "SELECT status, at FROM imports WHERE market = ? AND ticker = ? AND tf = ? AND month = ?",
            (market, ticker, tf, ym)).fetchone()
        if prev and (prev[0] == "done" or (prev[0] == "absent" and now_s - prev[1] < _RETRY_ABSENT_AFTER_S)):
            res["skipped"] += 1
            continue
        url = archive_url(market, ticker, tf, year, month)
        try:
            raw = fetch(url)
            if raw is None:
                _set_status(conn, market, ticker, tf, ym, "absent")
                res["absent"] += 1
                continue
            layout_str, rows = parse_csv_gz(raw, market)
            if not rows:
                _set_status(conn, market, ticker, tf, ym, "absent", note="empty file")
                res["absent"] += 1
                continue
            if cal is None:
                found = calibrate(market, ticker, tf, layout_str, rows)
                if found is None:
                    _set_status(conn, market, ticker, tf, ym, "unverified",
                                rows=len(rows), note="no overlap with API data to verify against")
                    res["unverified"] += 1
                    continue
                cal = {"layout": found["layout"], "vol_col": found["vol_col"], "vol_scale": found["vol_scale"]}
                conn.execute(
                    "INSERT OR REPLACE INTO import_calibration (market, ticker, tf, layout, vol_col, vol_scale, compared, at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (market, ticker, tf, cal["layout"], cal["vol_col"], cal["vol_scale"], found["compared"], now_s))
                logger.info(f"[ARCHIVE] {ticker} {tf} verified on {found['compared']} bars: "
                            f"volume column {cal['vol_col']}, scale {cal['vol_scale']:.6g}")
            layout = cal["layout"].split(",")
            if len(layout_str.split(",")) != len(layout):
                raise ArchiveError(f"column count changed ({layout_str} vs {cal['layout']})")
            out = []
            for r in rows:
                b = _bar_from_row(layout, r, cal["vol_col"])
                if b is None:
                    continue
                ts, o, h, l, c, v = b
                clean = _c._clean_bar([ts, o, h, l, c, v * cal["vol_scale"]])
                if clean is not None and clean[0] % tf_ms == 0:
                    out.append(clean)
            out.sort(key=lambda r: r[0])
            conn.execute("BEGIN IMMEDIATE")
            try:
                before = conn.total_changes
                conn.executemany(
                    "INSERT OR IGNORE INTO candles (market, ticker, tf, ts, o, h, l, c, v) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [(market, ticker, tf) + r for r in out])
                added = conn.total_changes - before
                _set_status(conn, market, ticker, tf, ym, "done", rows=len(out), new_rows=added)
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            res["files"] += 1
            res["new_rows"] += added
            res["scale"] = cal["vol_scale"]
            if progress:
                progress(f"{ticker} {tf} {ym}: +{added}")
        except ArchiveError as e:
            logger.warning(f"[ARCHIVE] {ticker} {tf} {ym}: {e}")
            _set_status(conn, market, ticker, tf, ym, "failed", note=str(e))
            res["failed"] += 1
            if "refusing" in str(e) or "prices differ" in str(e):
                break          # a wrong layout/unit will be wrong in every other month too
    return res


# ── background job (one at a time) ─────────────────────────────────────
_job_lock = threading.Lock()
_job: Dict[str, Any] = {"running": False}
_stop = threading.Event()


def job_state() -> Dict[str, Any]:
    return dict(_job)


def request_stop() -> None:
    _stop.set()


async def run_import(tickers: List[str], tfs: List[str], market: Optional[str] = None) -> Dict[str, Any]:
    """Imports all given pairs x timeframes, one series at a time (the host is rate-friendly
    and the DB is single-writer). Only one job runs at a time."""
    import config as _cfg
    market = market or ("futures" if _cfg.MARKET_MODE == "futures" else "spot")
    if not _job_lock.acquire(blocking=False):
        raise ArchiveError("an archive import is already running")
    _stop.clear()
    series = [(t, f) for t in tickers for f in tfs]
    _job.clear()
    _job.update({"running": True, "market": market, "total": len(series), "done": 0, "current": None,
                 "new_rows": 0, "started": int(time.time()), "results": []})
    try:
        for t, f in series:
            if _stop.is_set():
                break
            _job["current"] = f"{t} {f}"
            r = await asyncio.to_thread(import_series, market, t, f, _download, None, _stop)
            _job["done"] += 1
            _job["new_rows"] += r["new_rows"]
            _job["results"].append({"ticker": t, "tf": f, **r})
        return job_state()
    finally:
        _job["running"] = False
        _job["current"] = None
        _job_lock.release()
