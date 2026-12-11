"""
news_feed.py — free crypto headlines for the AI verdict (no API keys).

Gemini's built-in Google Search grounding is slow, billed per query and fails with
404/429 on its own side. Instead the bot collects the news background itself from
public RSS feeds and hands it to Gemini as plain text inside the prompt, so the
request stays an ordinary, fast text request.

Design rules:
  * NEVER raises and never blocks a verdict for long: every source has its own short
    timeout, the whole refresh has a hard cap, and a failed feed just means fewer
    (or no) headlines — the caller tells the model the news is unavailable.
  * One shared cache. Headlines are refreshed at most every _CACHE_TTL_S seconds no
    matter how many signals fire; a failed refresh is not retried for _RETRY_AFTER_FAIL_S
    seconds, and data from a source that failed is kept (up to _STALE_MAX_S) rather than lost.
  * Headlines are third-party text: they are stripped of markup/control characters,
    length-capped and passed to the model as JSON data (see ai_filter.build_prompt).
  * RSS/Atom is parsed with the standard library; documents that declare entities
    (the "billion laughs" family) are rejected and the download size is capped.
"""

import asyncio
import html
import logging
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional

import aiohttp

logger = logging.getLogger(__name__)

# (name, url) — public feeds, no key needed. A source that changes its URL or starts
# refusing requests only drops out; `!ai news test` shows which ones answer.
# (CoinDesk answered HTTP 429 and Decrypt timed out from the production host, so both were dropped.)
SOURCES = (
    ("Cointelegraph", "https://cointelegraph.com/rss"),
    ("The Block", "https://www.theblock.co/rss.xml"),
    ("CryptoSlate", "https://cryptoslate.com/feed/"),
    ("CryptoPotato", "https://cryptopotato.com/feed/"),
    ("Bitcoin Magazine", "https://bitcoinmagazine.com/feed"),
    ("Blockworks", "https://blockworks.co/feed"),
)

_CACHE_TTL_S = 600            # refresh at most every 10 minutes
_RETRY_AFTER_FAIL_S = 120     # when EVERY source failed, wait this long before trying again
_STALE_MAX_S = 3 * 3600       # keep serving a failed source's last data for up to 3 hours
_SOURCE_TIMEOUT_S = 4.0       # per feed
_TOTAL_TIMEOUT_S = 6.0        # whole refresh (also the longest a verdict can wait for news)
_MAX_BYTES = 1_500_000        # per feed
_MAX_PER_SOURCE = 40          # newest items kept from each feed
_MAX_TITLE_CHARS = 160

_ASSET_MAX_AGE_H = 48         # headlines about the traded coin
_MARKET_MAX_AGE_H = 12        # market-wide / risk headlines
_ASSET_LIMIT = 6
_MARKET_LIMIT = 8
_DUP_JACCARD = 0.5            # two headlines this similar are the same story

_USER_AGENT = "Mozilla/5.0 (compatible; mufca-bot news reader)"

# Coin ticker -> names it goes by in headlines (the bare ticker is matched too, if >= 3 letters).
_ALIASES: Dict[str, tuple] = {
    "BTC": ("bitcoin",), "ETH": ("ethereum", "ether"), "SOL": ("solana",), "XRP": ("ripple",),
    "BNB": ("binance coin", "bnb chain"), "DOGE": ("dogecoin",), "ADA": ("cardano",),
    "AVAX": ("avalanche",), "LINK": ("chainlink",), "DOT": ("polkadot",), "LTC": ("litecoin",),
    "TRX": ("tron",), "TON": ("toncoin",), "POL": ("polygon",), "MATIC": ("polygon",),
    "ATOM": ("cosmos",), "NEAR": ("near protocol",), "APT": ("aptos",), "ARB": ("arbitrum",),
    "OP": ("optimism",), "SUI": ("sui network",), "SHIB": ("shiba inu",), "PEPE": ("pepe coin",),
    "BCH": ("bitcoin cash",), "XLM": ("stellar",), "ETC": ("ethereum classic",),
}

# Market-wide headlines worth showing next to ANY signal: the two majors plus the event
# types the verdict's news_risk field is about (regulation, hacks, listings, unlocks,
# macro releases, exchange problems).
_MARKET_RE = re.compile(
    r"\b(bitcoin|btc|ethereum|ether|crypto(?:currency)?|stablecoin|usdt|tether|usdc|"
    r"sec|cftc|etf|fed|fomc|cpi|inflation|rate cut|rate hike|tariff|regulat\w*|lawsuit|sues?|ban(?:s|ned)?|"
    r"hack(?:s|ed|er|ers)?|exploit(?:s|ed)?|breach|stolen|drain(?:s|ed)?|outage|halts?|suspends?|"
    r"delist\w*|unlock\w*|liquidat\w*|bankrupt\w*|insolven\w*|depeg\w*|"
    r"binance|coinbase|okx|bybit|kraken|gate\.io)\b",
    re.IGNORECASE,
)

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")
_WORD_RE = re.compile(r"[a-z0-9]{3,}")

# ---- shared cache -------------------------------------------------------------------
# per source: {"items": [...], "ts": monotonic time of the last successful read,
#              "status": "ok" | error text, "count": int, "latency_s": float}
_by_source: Dict[str, Dict[str, Any]] = {}
_next_refresh_at = 0.0        # monotonic; 0 = refresh on first use
_lock = asyncio.Lock()        # bot and web API share one event loop (see main.py)


# =====================================================================
# 🧹  PARSING
# =====================================================================
def _local(tag: Any) -> str:
    return tag.rsplit("}", 1)[-1].lower() if isinstance(tag, str) else ""


def _clean(text: Optional[str], limit: int) -> str:
    t = html.unescape(_TAG_RE.sub(" ", text or ""))
    t = _CTRL_RE.sub(" ", t)
    return _WS_RE.sub(" ", t).strip()[:limit]


def _parse_ts(value: Optional[str]) -> Optional[datetime]:
    s = (value or "").strip()
    if not s:
        return None
    dt: Optional[datetime] = None
    try:
        dt = parsedate_to_datetime(s)            # RSS: RFC 822
    except (TypeError, ValueError, IndexError):
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))   # Atom / dc:date: ISO 8601
        except ValueError:
            return None
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def parse_feed(raw: bytes, source: str) -> List[Dict[str, Any]]:
    """Items of an RSS 2.0 / Atom document as {title, link, source, ts}, newest first,
    at most _MAX_PER_SOURCE. Items without a title or a date are skipped (an undated
    headline cannot be judged for freshness). Raises ValueError on a document that is
    unsafe or not XML."""
    if b"<!entity" in raw.lower():
        raise ValueError("document declares entities")
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as e:
        raise ValueError(f"not valid XML ({e})") from None

    items: List[Dict[str, Any]] = []
    for el in root.iter():
        if _local(el.tag) not in ("item", "entry"):
            continue
        title = link = date = ""
        for ch in el:
            name = _local(ch.tag)
            if name == "title":
                title = _clean("".join(ch.itertext()), _MAX_TITLE_CHARS)
            elif name == "link":
                href = (ch.get("href") or ch.text or "").strip()
                if href and (not link or ch.get("rel") in (None, "alternate")):
                    link = href
            elif name in ("pubdate", "published", "updated", "date") and not date:
                date = (ch.text or "").strip()
        ts = _parse_ts(date)
        if not title or ts is None:
            continue
        items.append({
            "title": title,
            "link": link if link.lower().startswith(("http://", "https://")) else "",
            "source": source,
            "ts": ts,
        })
    items.sort(key=lambda i: i["ts"], reverse=True)
    return items[:_MAX_PER_SOURCE]


# =====================================================================
# 🌐  FETCHING + CACHE
# =====================================================================
async def _read_capped(resp: aiohttp.ClientResponse) -> bytes:
    chunks: List[bytes] = []
    size = 0
    async for chunk in resp.content.iter_chunked(65536):
        size += len(chunk)
        if size > _MAX_BYTES:
            raise ValueError("feed too large")
        chunks.append(chunk)
    return b"".join(chunks)


async def _fetch_one(session: aiohttp.ClientSession, name: str, url: str) -> Dict[str, Any]:
    """One feed -> {"name", "items" (None on failure), "status", "latency_s"}. Never raises."""
    started = time.monotonic()
    try:
        async with session.get(url, headers={"User-Agent": _USER_AGENT,
                                             "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml"}) as resp:
            if resp.status != 200:
                raise ValueError(f"HTTP {resp.status}")
            raw = await _read_capped(resp)
        items = parse_feed(raw, name)
        status = "ok" if items else "no items"
        return {"name": name, "items": items if items else None, "status": status,
                "latency_s": round(time.monotonic() - started, 1)}
    except TimeoutError:
        status = "timeout"
    except aiohttp.ClientError as e:
        status = type(e).__name__
    except ValueError as e:
        status = str(e)[:80]
    except Exception as e:
        status = type(e).__name__
    logger.warning(f"[NEWS] {name}: {status}")
    return {"name": name, "items": None, "status": status, "latency_s": round(time.monotonic() - started, 1)}


async def _refresh() -> int:
    """Re-reads every source concurrently and updates the cache. Returns how many
    sources answered. A source that failed keeps its previous items."""
    global _next_refresh_at
    timeout = aiohttp.ClientTimeout(total=_SOURCE_TIMEOUT_S)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        results = await asyncio.gather(*(_fetch_one(session, n, u) for n, u in SOURCES))
    now = time.monotonic()
    ok = 0
    for r in results:
        entry = _by_source.setdefault(r["name"], {"items": [], "ts": 0.0, "count": 0})
        entry["status"] = r["status"]
        entry["latency_s"] = r["latency_s"]
        if r["items"] is not None:
            entry["items"], entry["ts"], entry["count"] = r["items"], now, len(r["items"])
            ok += 1
    _next_refresh_at = now + (_CACHE_TTL_S if ok else _RETRY_AFTER_FAIL_S)
    return ok


async def _ensure_fresh(force: bool = False) -> None:
    global _next_refresh_at
    if not force and time.monotonic() < _next_refresh_at:
        return
    async with _lock:
        if not force and time.monotonic() < _next_refresh_at:
            return   # another signal refreshed while this one waited
        try:
            await asyncio.wait_for(_refresh(), _TOTAL_TIMEOUT_S)
        except Exception as e:   # includes the overall timeout
            logger.warning(f"[NEWS] refresh failed: {type(e).__name__}")
            _next_refresh_at = time.monotonic() + _RETRY_AFTER_FAIL_S


def _cached_items() -> List[Dict[str, Any]]:
    """Items of every source whose data is not older than _STALE_MAX_S."""
    now = time.monotonic()
    out: List[Dict[str, Any]] = []
    for entry in _by_source.values():
        if entry["items"] and now - entry["ts"] <= _STALE_MAX_S:
            out.extend(entry["items"])
    return out


# =====================================================================
# 🎯  SELECTION
# =====================================================================
def base_symbol(pair: Optional[str]) -> str:
    """'BTC/USDT', 'BTC/USDT:USDT', 'BTCUSDT' -> 'BTC'; leading '1000' of 1000PEPE is dropped."""
    s = str(pair or "").upper().strip()
    s = re.split(r"[/:_\-]", s)[0]
    s = re.sub(r"(USDT|USDC|USD|BUSD)$", "", s) if len(s) > 5 else s
    return re.sub(r"^\d+", "", s)


def _asset_regex(symbol: str) -> Optional["re.Pattern[str]"]:
    """Names of the coin match in any case; the bare ticker only as written in capitals
    and only from 3 letters (avoids "sol", "dot", "near", "op" inside ordinary words)."""
    alts: List[str] = []
    names = [re.escape(n) for n in _ALIASES.get(symbol, ())]
    if names:
        alts.append(r"(?i:(?<![A-Za-z0-9])(?:" + "|".join(names) + r")(?![A-Za-z0-9]))")
    if len(symbol) >= 3:
        alts.append(r"(?<![A-Za-z0-9])" + re.escape(symbol) + r"(?![A-Za-z0-9])")
    return re.compile("|".join(alts)) if alts else None


def _tokens(title: str) -> frozenset:
    return frozenset(_WORD_RE.findall(title.lower()))


def _is_duplicate(tokens: frozenset, kept: List[frozenset]) -> bool:
    if not tokens:
        return False
    for other in kept:
        union = len(tokens | other)
        if union and len(tokens & other) / union >= _DUP_JACCARD:
            return True
    return False


def select_headlines(items: List[Dict[str, Any]], symbol: str,
                     now: Optional[datetime] = None) -> Dict[str, List[Dict[str, Any]]]:
    """Pure selection step: {"asset": [...], "market": [...]}.

    asset  — headlines naming the traded coin, up to _ASSET_MAX_AGE_H old
    market — headlines on the majors / market-risk events (see _MARKET_RE), up to
             _MARKET_MAX_AGE_H old, not already in `asset`
    Near-duplicate stories from different outlets are collapsed (the newest wins)."""
    now = now or datetime.now(timezone.utc)
    rx = _asset_regex(symbol)
    asset: List[Dict[str, Any]] = []
    market: List[Dict[str, Any]] = []
    kept: List[frozenset] = []

    for it in sorted(items, key=lambda i: i["ts"], reverse=True):
        age_h = (now - it["ts"]).total_seconds() / 3600
        if age_h < -0.2 or age_h > _ASSET_MAX_AGE_H:   # future-dated or too old
            continue
        title = it["title"]
        is_asset = bool(rx and rx.search(title)) and len(asset) < _ASSET_LIMIT
        is_market = (not is_asset and age_h <= _MARKET_MAX_AGE_H
                     and len(market) < _MARKET_LIMIT and bool(_MARKET_RE.search(title)))
        if not (is_asset or is_market):
            continue
        tok = _tokens(title)
        if _is_duplicate(tok, kept):
            continue
        kept.append(tok)
        row = {"age_h": round(max(age_h, 0.0), 1), "source": it["source"], "title": title, "link": it.get("link", "")}
        (asset if is_asset else market).append(row)
    return {"asset": asset, "market": market}


async def get_news(pair: Optional[str]) -> Dict[str, Any]:
    """Headlines for one signal. Never raises.

    Returns {"status", "symbol", "asset": [...], "market": [...], "sources_ok": int}:
      "ok"          — at least one relevant headline
      "empty"       — the feeds answered, nothing relevant and fresh in them
      "unavailable" — no feed has delivered data (down, blocked, or timed out)
    Every headline row is {age_h, source, title, link}."""
    symbol = base_symbol(pair)
    empty = {"symbol": symbol, "asset": [], "market": [], "sources_ok": 0}
    try:
        await _ensure_fresh()
        items = _cached_items()
        if not items:
            return {"status": "unavailable", **empty}
        sel = select_headlines(items, symbol)
        sources_ok = sum(1 for e in _by_source.values() if e["items"] and time.monotonic() - e["ts"] <= _STALE_MAX_S)
        return {"status": "ok" if (sel["asset"] or sel["market"]) else "empty",
                "symbol": symbol, "sources_ok": sources_ok, **sel}
    except Exception as e:
        logger.warning(f"[NEWS] could not collect headlines: {type(e).__name__}: {e}")
        return {"status": "unavailable", **empty}


# =====================================================================
# 🩺  CONNECTION TEST (!ai news test)
# =====================================================================
async def test_feeds() -> Dict[str, Any]:
    """Forces a refresh now (ignoring the cache) and reports every source:
    {"ok": bool, "sources": [{"name", "ok", "count", "latency_s", "status"}]}. Never raises."""
    try:
        await _ensure_fresh(force=True)
    except Exception as e:
        logger.warning(f"[NEWS] test failed: {type(e).__name__}: {e}")
    rows = []
    for name, _url in SOURCES:
        e = _by_source.get(name)
        if e is None:
            rows.append({"name": name, "ok": False, "count": 0, "latency_s": None, "status": "not fetched"})
        else:
            rows.append({"name": name, "ok": e["status"] == "ok", "count": e["count"],
                         "latency_s": e.get("latency_s"), "status": e["status"]})
    return {"ok": any(r["ok"] for r in rows), "sources": rows}
