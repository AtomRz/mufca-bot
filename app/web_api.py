"""
MUFCA — Web API
FastAPI backend for the web dashboard. Runs in the SAME process and asyncio
loop as the Discord bot (see main.py) — reuses bot.state, bot._exchange_ref,
and config.py as-is, no separate indicator recomputation by a second scanner.

Endpoints:
  GET  /api/status                      — summary across all pairs/TFs (like !status)
  GET  /api/pairs                       — list of tickers
  POST /api/pairs                       — add a ticker {"ticker": "DOGE/USDT"}
  DELETE /api/pairs/{ticker}            — remove a ticker
  GET  /api/chart?ticker=...&tf=...     — JSON for the chart (candles+FRAMA+BB+S/R+MFI)
  GET  /api/config                      — all editable settings as one object
  POST /api/config/mode                 — {"mode": "spot"|"futures"}
  POST /api/config/htf                  — {"htf": "4h"}
  POST /api/config/utha                 — {"enabled": true}
  POST /api/config/chop                 — {"tf": "1h", "value": 55.0}
  POST /api/config/tpconfig             — {"param": "mode"|"limit"|"keep"|"percentile"|"safe", "value": ...}
  GET/POST/DELETE /api/backups[/{id}[/download|/restore]] — backups of signals_history.json (Backup tab)
  GET /api/db-export/{mufca|candles} — snapshot of a SQLite database for offline testing (Backup tab)
  GET /api/structcheck — read-only: would taking only structure-confirmed trades have paid in net PnL
  GET /api/history/sources, POST /api/history/sources/tag — origin of stored records
  POST /api/history/reconcile (job) + /api/history/reconcile/apply — backtest audit / fill / backfill
  GET /api/history/duplicates, POST /api/history/duplicates/remove — duplicates an audit added
  POST /api/history/rawfill (job) — raw_mfe/raw_mae for stored backtest records, from the bars after entry
  POST /api/history/compfill (job) — confidence_components for stored backtest records, by replaying the current logic
  WS   /ws/live                         — broadcasts new bars/signals/trade closures
"""

import asyncio
import logging
import math
import re
import secrets
import time
from collections import defaultdict
from typing import Optional, List, Set
from urllib.parse import unquote

import ccxt
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, FileResponse
from starlette.responses import Response
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

import os as _os


def _env_flag(name: str) -> bool:
    return _os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


# 🆕 Interactive API docs (/docs, /redoc, /openapi.json) sit outside the
# /api/* auth gate and would publish the whole endpoint schema to anyone who
# can reach the port — off by default, WEB_ENABLE_DOCS=1 turns them back on
# for development.
_DOCS_ON = _env_flag("WEB_ENABLE_DOCS")
app = FastAPI(
    title="MUFCA Web API",
    docs_url="/docs" if _DOCS_ON else None,
    redoc_url="/redoc" if _DOCS_ON else None,
    openapi_url="/openapi.json" if _DOCS_ON else None,
)

# 🆕 Circular import, same pattern as discord_commands.py: bot.py imports
# web_api at the very bottom, once bot/state/config are already set up.
import bot as core
import config as _cfg
from config import TIMEFRAMES, CHOP_THRESHOLD, save_mode, save_htf, save_htf_by_tf, save_tp_config, save_filter_toggles, save_tp1_sl_mode, save_discord_notifications_enabled, save_shock_guard_block_entries, save_system_alerts_enabled, save_hurst_window, save_hurst_config
from signals import make_state, clear_htf_cache
from chart_data import get_chart_data, get_market_pulse
import trendlines
from state import (load_signals_history, save_signals_history, delete_signal_record, analyze_confidence_components,
                   normalize_origin, record_matches_origin, cancel_open_records_for_ticker)
import push as _push
import storage
import derivatives
import onchain as _onchain
import spread
import shock_guard
import market_hours
import ai_filter
import news_feed
import testnet_trader
import app_version
import shadow as shadow_mod
import filter_stats as filter_stats_mod
import sim_jobs
import history_backup
import db_export
import history_tools


# =====================================================================
# 🔒  HTTP BASIC AUTH — protects both /api/* and the frontend's static assets.
# If WEB_USERNAME/WEB_PASSWORD aren't set in .env, the dashboard stays open
# (for local development), but we loudly warn in the logs on every startup so
# this can't go unnoticed.
# =====================================================================
if not _cfg.WEB_USERNAME or not _cfg.WEB_PASSWORD:
    logger.warning(
        "[AUTH] ⚠️  WEB_USERNAME/WEB_PASSWORD not set in .env — the web dashboard "
        "IS OPEN WITHOUT AUTHENTICATION. Anyone with access to port 8585 can "
        "change the bot's settings. Set both values in .env to enable protection."
    )


# =====================================================================
# 🚫  RATE LIMITING — locks out an IP after a run of failed login attempts.
# Without this, Basic Auth exposed to the internet can be brute-forced an
# unlimited number of times. In-memory (resets on container restart) — for a
# personal dashboard that's enough; a distributed brute-force isn't a
# realistic scenario here.
# =====================================================================
_LOCKOUT_THRESHOLD = 5             # this many failed attempts in a row...
_LOCKOUT_WINDOW_SECONDS = 300      # ...within this window...
_LOCKOUT_DURATION_SECONDS = 900    # ...triggers a 15-minute lockout

_failed_attempts: dict = defaultdict(list)
_locked_until: dict = {}


# 🆕 Proxy headers (CF-Connecting-IP / X-Forwarded-For) are only meaningful when
# the app really sits behind a reverse proxy/tunnel that sets them. Without one
# they are plain client-supplied text, so trusting them lets an attacker pick
# their own "IP" per request and dodge the lockout. Off by default (LAN use);
# set WEB_TRUST_PROXY_HEADERS=1 only when ALL traffic comes through such a
# proxy and port 8585 is not reachable directly.
_TRUST_PROXY_HEADERS = _env_flag("WEB_TRUST_PROXY_HEADERS")


def _get_client_ip(scope) -> str:
    """The address used for lockout accounting.

    Direct/LAN access (default): the socket peer address.
    Behind Cloudflare/reverse proxy (WEB_TRUST_PROXY_HEADERS=1): the real
    visitor address from the proxy's headers — scope['client'] would then be
    the proxy's own address, shared by every visitor."""
    if _TRUST_PROXY_HEADERS:
        headers = dict(scope.get("headers") or [])
        # cf-connecting-ip is overwritten by Cloudflare itself, so a visitor can't forge it.
        value = headers.get(b"cf-connecting-ip")
        if value:
            return value.decode("utf-8", errors="ignore").strip()
        # A proxy appends the address it actually saw at the END of
        # X-Forwarded-For; the first element is whatever the client sent.
        value = headers.get(b"x-forwarded-for")
        if value:
            return value.decode("utf-8", errors="ignore").split(",")[-1].strip()
    client = scope.get("client")
    return client[0] if client else "unknown"


def _is_locked_out(ip: str) -> bool:
    until = _locked_until.get(ip)
    return until is not None and time.time() < until


def _prune_lockout_state(now: float):
    """Drops expired entries so the two dicts can't grow without bound."""
    for ip in [i for i, until in _locked_until.items() if until <= now]:
        _locked_until.pop(ip, None)
        _failed_attempts.pop(ip, None)
    for ip in [i for i, ts in _failed_attempts.items()
               if not ts or now - ts[-1] >= _LOCKOUT_WINDOW_SECONDS]:
        if ip not in _locked_until:
            _failed_attempts.pop(ip, None)


def _record_failed_attempt(ip: str):
    now = time.time()
    if len(_failed_attempts) > 1000:
        _prune_lockout_state(now)
    attempts = [t for t in _failed_attempts[ip] if now - t < _LOCKOUT_WINDOW_SECONDS]
    attempts.append(now)
    _failed_attempts[ip] = attempts
    if len(attempts) >= _LOCKOUT_THRESHOLD:
        _locked_until[ip] = now + _LOCKOUT_DURATION_SECONDS
        logger.warning(
            f"[AUTH] IP {ip} locked out for {_LOCKOUT_DURATION_SECONDS}s "
            f"after {len(attempts)} failed login attempts"
        )


def _record_success(ip: str):
    _failed_attempts.pop(ip, None)
    _locked_until.pop(ip, None)


# =====================================================================
# 🎫  WS TICKETS — short-lived, single-use tokens for the WebSocket handshake.
# The browser WebSocket API can't set custom headers, so something has to go
# in a URL query parameter instead — and anything in a query parameter ends
# up in access logs (uvicorn/nginx/Cloudflare) in plain text. This used to be
# the raw base64(login:password) — a permanent, real password. Now it's a
# ticket: lives 30 seconds, single-use, worthless after half a minute, and
# reveals nothing about the real credentials even if a greedy CI/CD system or
# Cloudflare keeps it in logs forever.
# =====================================================================
_WS_TICKET_TTL_SECONDS = 30
_ws_tickets: dict = {}


def _issue_ws_ticket() -> str:
    # 🆕 FIX: tickets that were issued but never used (page closed before the
    # socket opened) stayed in the dict forever. Purge expired ones on issue.
    now = time.time()
    for t in [t for t, exp in _ws_tickets.items() if exp <= now]:
        _ws_tickets.pop(t, None)
    ticket = secrets.token_urlsafe(32)
    _ws_tickets[ticket] = time.time() + _WS_TICKET_TTL_SECONDS
    return ticket


def _consume_ws_ticket(ticket: str) -> bool:
    expiry = _ws_tickets.pop(ticket, None)  # pop — single-use, won't work a second time
    return expiry is not None and time.time() < expiry


class BasicAuthASGIMiddleware:
    """A pure ASGI middleware (not BaseHTTPMiddleware!) — that one can't see
    the websocket scope, and /ws/live also needs to require auth, otherwise
    the signal feed stays open even when the rest of the API is protected."""

    def __init__(self, app):
        self.app = app

    @staticmethod
    def _check_basic_value(raw_b64: str) -> bool:
        import base64
        try:
            decoded = base64.b64decode(raw_b64).decode("utf-8")
            user, _, pwd = decoded.partition(":")
        except Exception:
            return False
        # constant-time comparison — don't let response timing reveal correctness.
        # Compare BYTES: secrets.compare_digest() raises TypeError for a str that holds
        # a non-ASCII character, which (a) made a login with a non-ASCII password
        # impossible and (b) turned any request carrying such credentials into an
        # unhandled 500 that was never counted as a failed attempt. Both halves are
        # always evaluated (no short-circuit) so timing doesn't reveal a valid username.
        user_ok = secrets.compare_digest(user.encode("utf-8"), _cfg.WEB_USERNAME.encode("utf-8"))
        pwd_ok = secrets.compare_digest(pwd.encode("utf-8"), _cfg.WEB_PASSWORD.encode("utf-8"))
        return user_ok and pwd_ok

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)

        # Only protect /api/* and /ws/* — serve the frontend's static assets
        # (index.html, JS/CSS bundle) freely, otherwise the browser shows ITS
        # OWN native Basic Auth popup over our custom login screen before
        # React even gets a chance to render. /api/health is also exempt —
        # it's the liveness probe for the Docker HEALTHCHECK, which has no
        # (and shouldn't have) credentials, and it returns nothing sensitive.
        path = scope.get("path", "")
        if not (path.startswith("/api/") or path.startswith("/ws/")) or path == "/api/health":
            return await self.app(scope, receive, send)

        if not _cfg.WEB_USERNAME or not _cfg.WEB_PASSWORD:
            return await self.app(scope, receive, send)  # auth disabled — no credentials set

        ip = _get_client_ip(scope)
        if _is_locked_out(ip):
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4429})
                return
            response = Response(content="Too many failed attempts, try again later", status_code=429)
            await response(scope, receive, send)
            return

        headers = dict(scope.get("headers") or [])
        auth_header = headers.get(b"authorization", b"").decode("utf-8", errors="ignore")

        authorized = False
        if auth_header.startswith("Basic "):
            authorized = self._check_basic_value(auth_header[6:])

        if not authorized and scope["type"] == "websocket":
            from urllib.parse import parse_qs
            qs = parse_qs(scope.get("query_string", b"").decode("utf-8", errors="ignore"))
            ticket = (qs.get("ticket") or [None])[0]
            if ticket and _consume_ws_ticket(ticket):
                authorized = True

        if authorized:
            _record_success(ip)
            return await self.app(scope, receive, send)

        # 🆕 FIX: a request that carried NO credentials at all (the browser's
        # first probe before the login screen, a stale tab, a health script)
        # is not a password guess. Counting it meant a few such requests
        # could lock the owner out of their own dashboard for 15 minutes.
        # Only requests that actually presented credentials/a ticket count.
        _presented = bool(auth_header) or (
            scope["type"] == "websocket" and b"ticket=" in (scope.get("query_string") or b"")
        )
        if _presented:
            _record_failed_attempt(ip)

        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4401})
            return

        response = Response(
            content="Authentication required",
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="MUFCA"'},
        )
        await response(scope, receive, send)


app.add_middleware(BasicAuthASGIMiddleware)

# =====================================================================
# 📡  WEBSOCKET BROADCAST
# =====================================================================
_ws_clients: Set[WebSocket] = set()


async def broadcast_event(event: dict):
    """Broadcasts an event to all connected clients. Called from bot.py.

    Each send is bounded by a timeout — a slow/stuck client shouldn't be able
    to stall delivery to every other connected client."""
    dead = []
    for ws in _ws_clients:
        try:
            await asyncio.wait_for(ws.send_json(event), timeout=2.0)
        except Exception:
            dead.append(ws)
    for ws in dead:
        _ws_clients.discard(ws)


@app.websocket("/ws/live")
async def ws_live(websocket: WebSocket):
    await websocket.accept()
    _ws_clients.add(websocket)
    try:
        while True:
            # The client only sends keep-alive pings (see connectLive in api.js);
            # answer them so it can tell a live connection from a half-open one.
            msg = await websocket.receive_text()
            if msg == "ping":
                await websocket.send_text('{"type":"pong"}')
    except WebSocketDisconnect:
        pass
    finally:
        _ws_clients.discard(websocket)


# =====================================================================
# 📊  STATUS / PAIRS
# =====================================================================
@app.post("/api/ws-ticket")
async def issue_ws_ticket():
    """Short-lived (30 sec) single-use ticket for the WS handshake — see the
    comment on _issue_ws_ticket() above. The call itself is protected by the
    same Basic Auth middleware as the rest of /api/*, so only someone who
    already passed normal header-based auth can get a ticket."""
    return {"ticket": _issue_ws_ticket()}


@app.get("/api/onchain")
async def get_onchain():
    """On-chain bias snapshot (ETH exchange flow, Fear & Greed, BTC dominance,
    resulting TP/SL/leverage multipliers) — same data the Discord embeds show,
    now also available to the web dashboard. Reads bot.py's in-memory cache
    (refreshed hourly, persisted to disk — see config.load_onchain_bias_cache),
    doesn't trigger a fetch itself."""
    if not core.ONCHAIN_ENABLED:
        return {"enabled": False, "bias": None, "last_fetch": None}
    return {
        "enabled": True,
        "bias": core._onchain_bias_cache,
        "last_fetch": core._onchain_last_fetch or None,
    }


_trace_lock = asyncio.Lock()
_trace_cache: dict = {}          # (exchange lower, min_eth) -> (timestamp, result)
_TRACE_CACHE_SECONDS = 60


@app.get("/api/onchain/trace")
async def trace_onchain(exchange: str = "Binance", min_eth: float = 1000.0):
    """Finds an exchange's NEW wallets (same as Discord !ethtrace): big
    counterparties of its tracked wallets that the bot doesn't track yet.
    Read-only, ~23 Etherscan calls (15-30 s), so it is on demand only: calls are
    serialised and a result is reused for 60 s — repeated clicks can't hammer
    the Etherscan quota."""
    if not _cfg.ETHERSCAN_API_KEY:
        raise HTTPException(400, "ETHERSCAN_API_KEY is not set")
    if not (min_eth == min_eth and 0 <= min_eth <= 10_000_000):  # min_eth == min_eth rejects NaN
        raise HTTPException(400, "min_eth must be between 0 and 10,000,000")

    key = (exchange.strip().lower(), float(min_eth))
    async with _trace_lock:
        hit = _trace_cache.get(key)
        if hit and time.time() - hit[0] < _TRACE_CACHE_SECONDS:
            return hit[1]
        res = await _onchain.trace_exchange_wallets(exchange, min_eth)
        if res.get("error"):
            raise HTTPException(400, res["error"])
        res = {**res, "generated_at": time.time()}
        if res["wallets_checked"] > 0:  # don't cache a run where every fetch failed
            _trace_cache[key] = (time.time(), res)
        return res


_verify_cache: dict = {}         # (exchange lower, min_eth) -> (timestamp, result)
_VERIFY_CACHE_SECONDS = 60


@app.get("/api/onchain/verify")
async def verify_onchain(exchange: str = "Binance", min_eth: float = 1000.0):
    """Health check of an exchange's tracked wallets (same as Discord
    !ethverify): balance + last activity per wallet with a keep/remove verdict,
    and the untracked big counterparties classified add/review/skip.
    Read-only, ~2 Etherscan calls per wallet (25-45 s for Binance), so it is on
    demand only: it shares the trace lock (one Etherscan-heavy run at a time)
    and a result is reused for 60 s."""
    if not _cfg.ETHERSCAN_API_KEY:
        raise HTTPException(400, "ETHERSCAN_API_KEY is not set")
    if not (min_eth == min_eth and 0 <= min_eth <= 10_000_000):  # min_eth == min_eth rejects NaN
        raise HTTPException(400, "min_eth must be between 0 and 10,000,000")

    key = (exchange.strip().lower(), float(min_eth))
    async with _trace_lock:
        hit = _verify_cache.get(key)
        if hit and time.time() - hit[0] < _VERIFY_CACHE_SECONDS:
            return hit[1]
        res = await _onchain.verify_exchange_wallets(exchange, min_eth)
        if res.get("error"):
            raise HTTPException(400, res["error"])
        res = {**res, "generated_at": time.time()}
        if res["wallets_checked"] > 0:  # don't cache a run where every fetch failed
            _verify_cache[key] = (time.time(), res)
        return res


class WalletEditIn(BaseModel):
    exchange: str
    address: str
    label: Optional[str] = Field(default=None, max_length=60)


@app.post("/api/onchain/wallets")
async def add_onchain_wallet(body: WalletEditIn):
    """Starts tracking a wallet (the web "Add" button). Persisted in
    onchain_wallets.json on top of the defaults in onchain.py; takes effect on the
    next on-chain refresh. Adding a removed default wallet again undoes the removal."""
    try:
        res = _onchain.add_tracked_wallet(body.exchange, body.address, body.label)
    except _onchain.WalletEditError as e:
        raise HTTPException(e.status, str(e))
    _trace_cache.clear()    # both caches describe the old wallet set
    _verify_cache.clear()
    return res


@app.delete("/api/onchain/wallets")
async def remove_onchain_wallet(exchange: str, address: str):
    """Stops tracking a wallet (the web "Remove" button). The last wallet of an
    exchange cannot be removed."""
    try:
        res = _onchain.remove_tracked_wallet(exchange, address)
    except _onchain.WalletEditError as e:
        raise HTTPException(e.status, str(e))
    _trace_cache.clear()
    _verify_cache.clear()
    return res


@app.get("/api/derivatives")
async def get_derivatives(ticker: Optional[str] = None):
    """Funding rate / open interest bias for one pair — unlike /api/onchain
    (one global reading shared by every pair), this is per-ticker, so unlike
    the on-chain endpoint it actively calls derivatives.get_derivatives_bias()
    rather than just reading a cache — that function has its own TTL cache
    (config.DERIVATIVES_CACHE_TTL) internally, so repeated calls within the
    interval are cheap and don't trigger a real fetch each time."""
    if not _cfg.DERIVATIVES_ENABLED:
        return {"enabled": False, "bias": None}
    if _cfg.MARKET_MODE != "futures":
        return {"enabled": False, "bias": None, "note": "spot_mode"}

    ticker = unquote(ticker).upper().strip() if ticker else (_cfg.TICKERS[0] if _cfg.TICKERS else None)
    if not ticker:
        raise HTTPException(404, "No tracked pairs")
    if ticker not in _cfg.TICKERS:
        raise HTTPException(404, f"{ticker} is not tracked")

    exchange = core._exchange_ref
    if exchange is None:
        raise HTTPException(503, "The bot hasn't connected to the exchange yet, try again in a few seconds")

    bias = await derivatives.get_derivatives_bias(exchange, ticker)
    return {"enabled": True, "ticker": ticker, "bias": bias}


@app.get("/api/spread")
async def get_spread(ticker: Optional[str] = None):
    """Order book spread snapshot + filter status for one pair. Unlike
    /api/derivatives this always returns a snapshot (there's no separate
    "disabled" state to short-circuit on) — the spread is collected
    regardless of ENABLE_SPREAD_FILTER, that's the whole point of the
    warm-up design (see spread.py's module docstring). `filter_enabled`
    tells the frontend whether the gate is actually live right now."""
    ticker = unquote(ticker).upper().strip() if ticker else (_cfg.TICKERS[0] if _cfg.TICKERS else None)
    if not ticker:
        raise HTTPException(404, "No tracked pairs")
    if ticker not in _cfg.TICKERS:
        raise HTTPException(404, f"{ticker} is not tracked")

    exchange = core._exchange_ref
    if exchange is None:
        raise HTTPException(503, "The bot hasn't connected to the exchange yet, try again in a few seconds")

    snapshot = await spread.get_spread_snapshot(exchange, ticker)
    if snapshot is None:
        raise HTTPException(502, f"Could not fetch order book for {ticker}")

    return {
        "filter_enabled": _cfg.ENABLE_SPREAD_FILTER,
        "ticker": ticker,
        "snapshot": snapshot,
        "warmed_up": snapshot["sample_count"] >= _cfg.SPREAD_MIN_SAMPLES_FOR_ANOMALY,
        "min_samples_for_anomaly": _cfg.SPREAD_MIN_SAMPLES_FOR_ANOMALY,
    }


class SpreadResetIn(BaseModel):
    ticker: str


@app.post("/api/spread/reset")
async def reset_spread(body: SpreadResetIn):
    """Clears one pair's accumulated spread history, so its warm-up starts over.
    Same effect as Discord `!spread {ticker} reset yes`; the confirmation step
    lives in the web UI (two clicks), like the other destructive buttons."""
    ticker = unquote(body.ticker).upper().strip()
    if ticker not in _cfg.TICKERS:
        raise HTTPException(404, f"{ticker} is not tracked")
    cleared = spread.get_sample_count(ticker)
    spread.clear_ticker_cache(ticker)
    return {"ticker": ticker, "cleared_samples": cleared}


@app.get("/api/shadow")
async def get_shadow_status():
    """Top-bar "SHDW" lamp: which Entry switches are active (anything other
    than "allow"), plus how many shadow positions they have recorded so far
    (open / closed, per track+side) and when the last one was recorded.
    Light — reads two small JSON-backed dicts, no exchange calls."""
    status = shadow_mod.summary()
    status["blocks"] = {k: m for k, m in _cfg.ENTRY_BLOCK.items() if m != "allow"}
    # per pair/timeframe overrides that block something (an "allow" override
    # only re-enables an entry, so it is not a block)
    status["block_overrides"] = [
        {"ticker": t, "timeframe": tf, "key": k, "mode": m}
        for t, tfs in _cfg.entry_block_overrides_copy().items()
        for tf, modes in tfs.items()
        for k, m in modes.items() if m != "allow"
    ]
    return status


@app.get("/api/shock")
async def get_shock_status():
    """Top-bar "SHOCK" lamp: active market shocks (shock_guard) and an active
    exchange-wallet on-chain anomaly. Light — reads in-memory state only, no
    exchange calls. `alerts_muted` mirrors the Settings toggle that silences
    Discord/push for these alerts, so the lamp can say so in its tooltip."""
    anomaly = (core._onchain_bias_cache or {}).get("anomaly")
    return {
        "market_shocks": shock_guard.get_active_shocks(),
        "onchain_anomaly": anomaly if anomaly and anomaly.get("active") else None,
        "blocks_entries": bool(_cfg.SHOCK_GUARD_BLOCK_ENTRIES),
        "alerts_muted": not _cfg.SYSTEM_ALERTS_ENABLED,
    }


@app.get("/api/notifications")
async def get_notifications(limit: int = 50, after: Optional[int] = None):
    """The dashboard's notification feed (signals opened, TP1 hits, closed trades, market
    alerts), newest first. `after=<id>` returns only newer events (used to catch up after a
    reconnect). Stored in mufca.db, so every device sees the same list."""
    items = await asyncio.to_thread(storage.notif_list, limit, after)
    return {"items": items}


@app.get("/api/nyse")
async def get_nyse_status():
    """Top-bar "NYSE" lamp: pre-market / open / after-hours / closed, and when
    the state changes next. Informational only — nothing in the signal logic
    reads it. Light: the schedule is cached per New York day, no network calls.
    See market_hours.py for the exact response shape."""
    return market_hours.get_nyse_status()


@app.get("/api/components")
async def get_components(min_samples: int = 30, split: bool = False, shadow: bool = False, origin: str = "all", by_ticker: bool = False):
    """Reports whether the relative_strength / volume_profile confidence
    components (see calc_confidence() in signals.py) actually correlate
    with trade outcomes — same report as the Discord !components command,
    both call state.analyze_confidence_components() so the two can never
    drift out of sync. See that function's docstring for the exact shape
    of the response and why avg_raw_mfe is the metric worth trusting over
    win_rate/avg_mfe once it has enough samples of its own.

    split=true  — additionally bucket by track and regime (like !compsim).
    by_ticker=true — additionally bucket by pair. relative_strength is never
                  counted for BTC/USDT (it is the benchmark: its 0 means "n/a").
    shadow=true — add rows for entries an Entry switch blocked, replayed on
                  later bars (shadow.py); reported separately as src=shadow,
                  never pooled with real trades.
    origin=all|live|backtest — only stored records of that origin. Backtest
                  records get raw_mfe_pct from the bars after entry (new ones
                  when created, stored ones via POST /api/history/rawfill)."""
    return analyze_confidence_components(
        min_samples=min_samples,
        group_by=(["track", "regime"] if split else []) + (["ticker"] if by_ticker else []) or None,
        include_shadow=shadow,
        origin=_origin_param(origin),
    )


@app.get("/api/structcheck")
async def structcheck(side: str = "long", origin: str = "all", regime: str = ""):
    """Would an entry filter "only structure-confirmed trades" have paid in net PnL?
    Same read-only computation as the Discord !structcheck (structure_study.py).
    side = long | short; origin = all | live | backtest; regime = "" (any) | TREND | NORMAL."""
    import structure_study
    if side not in ("long", "short"):
        raise HTTPException(400, "side must be long or short")
    return await asyncio.to_thread(structure_study.analyze_structure_confirm, None, side,
                                   _origin_param(origin), regime or None)


class Tp1SimIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(3000, ge=300, le=20000)  # 🆕 bounded: was unbounded (negative/huge values reached the OHLCV paging loop)


class CompSimIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(3000, ge=300, le=20000)  # 🆕 bounded: was unbounded (negative/huge values reached the OHLCV paging loop)
    min_samples: int = Field(30, ge=1, le=10000)


def _sim_scope(ticker: Optional[str], tf: Optional[str]):
    """Validates the pair/timeframe scope of a simulation request.
    ticker/tf default to every tracked pair/timeframe when omitted."""
    ticker = ticker.upper().strip() if ticker else None
    scope_tickers = [ticker] if ticker else list(_cfg.TICKERS)
    scope_tfs = [tf] if tf else list(_cfg.TIMEFRAMES)
    for t in scope_tickers:
        if t not in _cfg.TICKERS:
            raise HTTPException(404, f"{t} is not a tracked pair")
    for f in scope_tfs:
        if f not in _cfg.TIMEFRAMES:
            raise HTTPException(404, f"{f} is not a tracked timeframe")
    exchange = core._exchange_ref
    if exchange is None:
        raise HTTPException(503, "The bot hasn't connected to the exchange yet, try again in a few seconds")
    return exchange, scope_tickers, scope_tfs


def _start_sim_job(kind: str, params: dict, run):
    try:
        job = sim_jobs.jobs.start(kind, params, run)
    except sim_jobs.SimBusy as busy:
        raise HTTPException(
            409,
            f"A {busy.job.kind} simulation is already running ({busy.job.done}/{busy.job.total}) — "
            f"wait for it to finish or cancel it first",
        )
    return JSONResponse(job.to_dict(include_result=False), status_code=202)


@app.post("/api/tp1sim")
async def run_tp1sim(body: Tp1SimIn):
    """🆕 (external review, TP1-mode comparison): compares breakeven/
    quarter_tp1/half_tp1/three_quarter_tp1 SL-after-TP1 modes on real
    historical OHLCV via dry-run backtests — same computation as the
    Discord !tp1sim command, both call signals.run_tp1_mode_comparison()
    so the two can never disagree. Never writes to signals_history.json or
    touches the live TP1_SL_MODE setting. See that function's docstring
    (signals.py) for the exact result shape.

    🆕 Runs as a BACKGROUND JOB: pairs × timeframes × 4 modes at thousands
    of bars takes minutes, longer than the ~100 s a Cloudflare Tunnel keeps an
    HTTP request open — the old synchronous response was dropped on the way
    back and the page showed nothing. This returns 202 + the job (id, status,
    progress) immediately; poll GET /api/sim-jobs/{id} for progress and the
    result (same shape the endpoint used to return directly). 409 if another
    simulation is already running."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_tp1_mode_comparison
    return _start_sim_job(
        "tp1sim",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars},
        lambda progress: run_tp1_mode_comparison(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress),
    )


@app.post("/api/compsim")
async def run_compsim(body: CompSimIn):
    """🆕 (external review, component-backtest): replays real historical
    OHLCV through a dry-run backtest with confidence_components
    reconstructed point-in-time (relative_strength/volume_profile, the
    same way calc_confidence() scores them live), then reports through
    the same analyze_confidence_components() /api/components uses — so
    a large, trustworthy n doesn't require waiting for the live bot to
    accumulate it. Same computation as the Discord !compsim command, both
    call signals.run_component_backtest(). Never writes to
    signals_history.json. See that function's docstring (signals.py) for
    the exact result shape (analyze_confidence_components()'s own
    report shape, plus a bar_coverage list).

    Slower than /api/tp1sim per pair/tf — each also fetches BTC as the
    relative-strength benchmark and runs get_market_structure() at every
    triggered signal.

    Background job, same contract as /api/tp1sim: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_component_backtest
    return _start_sim_job(
        "compsim",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "min_samples": body.min_samples},
        lambda progress: run_component_backtest(
            exchange, scope_tickers, scope_tfs, body.num_bars, body.min_samples, progress=progress),
    )


class FilterSimIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(3000, ge=300, le=20000)


@app.post("/api/filtersim")
async def run_filtersim(body: FilterSimIn):
    """Filter ablation (same computation as the Discord !filtersim, both call
    signals.run_filter_ablation()): the live filter setup vs each filter switched
    off/on one at a time, the trend cluster off together, and everything off, on
    real historical OHLCV via dry-run backtests, plus a funnel of how many raw
    triggers each filter rejected. Never writes to signals_history.json and
    touches no setting. See run_filter_ablation()'s docstring for the result shape.

    Background job, same contract as /api/tp1sim: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_filter_ablation
    return _start_sim_job(
        "filtersim",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars},
        lambda progress: run_filter_ablation(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress),
    )


class SmcSimIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(6000, ge=300, le=20000)


@app.post("/api/smcsim")
async def run_smcsim(body: SmcSimIn):
    """Smart Money Concepts event study (same computation as the Discord !smcsim,
    both call smc.run_smc_study()): liquidity sweeps, BOS/CHoCH, fair value gaps and
    "sweep then structure shift" detected on every closed candle of real history,
    each compared with the unconditional any-bar baseline over 6/12/24 bars
    (directional return and a +-1 ATR race). Research only: it feeds no entry, filter
    or setting, never writes to signals_history.json. See smc.py's docstring for the
    method and analyze_smc()'s for the result shape.

    Background job, same contract as /api/tp1sim: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    import smc
    return _start_sim_job(
        "smcsim",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars},
        lambda progress: smc.run_smc_study(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress),
    )


class AutoFilterIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(6000, ge=300, le=20000)
    apply: bool = True        # False = preview: report only, nothing pinned
    validate_oos: bool = True  # False = skip the out-of-sample check (max in-sample PnL, overfits)
    checks: bool = True        # per-filter flips + walk-forward must also pass (ignored when validate_oos is False)
    lenient: bool = False      # walk-forward only has to be "not not_robust" instead of "robust"


@app.post("/api/autofilter")
async def run_autofilter(body: AutoFilterIn):
    """Auto-tunes the entry filters per pair and timeframe (same computation as
    the Discord !autofilter, both call signals.run_filter_autotune()): one
    dry-run backtest per pair/timeframe recording every raw trigger, then an
    exhaustive search of the 8 backtestable filters' on/off sets for the best
    net PnL, guarded by a train/test split. With apply=true the sets that
    changed are pinned (GET /api/filter-overrides shows them, POST
    /api/filter-overrides/revert undoes the last apply); apply=false is a preview.

    Background job, same contract as /api/tp1sim: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_filter_autotune

    async def _run(progress):
        result = await run_filter_autotune(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress,
            validate=body.validate_oos, apply=body.apply, checks=body.checks,
            wf_mode="not_worse" if body.lenient else "robust")
        if result["applied"]:
            await broadcast_event({"type": "config_changed", "key": "filter_overrides", "value": None})
        return result

    return _start_sim_job(
        "autofilter",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars,
         "apply": body.apply, "validate": body.validate_oos, "checks": body.checks, "lenient": body.lenient},
        _run,
    )


class WalkFwdIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(6000, ge=300, le=20000)
    folds: Optional[int] = Field(None, ge=2, le=12)  # default: config.WALKFWD_FOLDS


@app.post("/api/walkfwd")
async def run_walkfwd(body: WalkFwdIn):
    """Rolling walk-forward check of the filter auto-tuner plus an audit of the pinned
    filter sets (same computation as the Discord !walkfwd, both call
    walk_forward.run_walk_forward()): for every pair/timeframe the history is cut into
    expanding-train / rolling-test folds, the tuner's own rule is applied to each training
    part and the set it would have chosen is traded on the next unseen block - summed, that
    is the out-of-sample value of re-tuning, against keeping the current set / everything on /
    everything off. Pinned sets are also compared with the set they replaced on the bars
    after they were pinned. Dry run: nothing is applied or written. See walk_forward.py's
    docstring for the method and run_walk_forward()'s for the result shape.

    Background job, same contract as /api/tp1sim: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    import walk_forward
    return _start_sim_job(
        "walkfwd",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "folds": body.folds},
        lambda progress: walk_forward.run_walk_forward(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress, folds=body.folds),
    )


class VolFitIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(3000, ge=300, le=20000)
    apply: bool = True         # False = preview: report only, nothing pinned
    validate_oos: bool = True  # False = skip the out-of-sample check (max in-sample gain, overfits)
    metrics: Optional[List[str]] = None  # candidates among bar/smooth/thin/how (default: all four)


@app.post("/api/volfit")
async def run_volfit(body: VolFitIn):
    """Auto-tunes the low-volume gate's metric AND threshold per pair and timeframe (same
    computation as the Discord !volfit, both call signals.run_volume_autotune()):
    one dry-run backtest per pair/timeframe recording every raw trigger with its
    value of each volume metric (bar / smooth / thin / how), then a grid of thresholds
    per metric replayed on top of the pair's current filter set, guarded by a
    train/test split, a noise gate that gets stricter with every extra metric, a
    minimum number of blocked trades and a plateau check; only the single best metric
    is tested out of sample. Nothing that proves itself = the gate is OFF for that
    pair/timeframe. With apply=true the changed thresholds are
    pinned (GET /api/volume-gate shows them, POST /api/volume-gate/revert undoes the
    last apply); apply=false is a preview. The gate's own switch is not touched.

    Background job, same contract as /api/tp1sim: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_volume_autotune
    if body.metrics is not None:
        bad = [m for m in body.metrics if m not in _cfg.VOLUME_GATE_METRICS]
        if bad or not body.metrics:
            raise HTTPException(400, f"metrics must be a non-empty subset of {', '.join(_cfg.VOLUME_GATE_METRICS)}")

    async def _run(progress):
        result = await run_volume_autotune(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress,
            validate=body.validate_oos, apply=body.apply, metrics=body.metrics)
        if result["applied"]:
            await broadcast_event({"type": "config_changed", "key": "volume_gate", "value": None})
        return result

    return _start_sim_job(
        "volfit",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars,
         "apply": body.apply, "validate": body.validate_oos},
        _run,
    )


@app.get("/api/volume-gate")
async def get_volume_gate():
    """The low-volume gate's settings: switch, default threshold, baseline window and
    the per-pair/timeframe thresholds pinned by the auto-tuner (with the stats that
    justified each). Cheap - no exchange calls; live ratios are GET /api/volume-gate/live."""
    return _cfg.get_volume_gate()


@app.get("/api/volume-gate/live")
async def get_volume_gate_live():
    """Current volume ratio of the last closed bar for every tracked pair/timeframe,
    the threshold in force and whether the gate would block right now. One OHLCV
    fetch per pair/timeframe, so call it on demand rather than polling."""
    import volume_gate
    exchange = core._exchange_ref
    if exchange is None:
        raise HTTPException(503, "The bot hasn't connected to the exchange yet, try again in a few seconds")
    gate = _cfg.get_volume_gate()
    rows = await volume_gate.current_ratios(exchange, list(_cfg.TICKERS), list(_cfg.TIMEFRAMES), gate["baseline_days"])
    return {"enabled": gate["enabled"], "baseline_days": gate["baseline_days"], "rows": rows}


class VolumeGateIn(BaseModel):
    enabled: Optional[bool] = None
    threshold: Optional[float] = None       # default minimum value
    metric: Optional[str] = None            # default metric: bar / smooth / thin / how
    baseline_days: Optional[int] = None     # baseline window length


@app.post("/api/config/volume-gate")
async def set_volume_gate(body: VolumeGateIn):
    """Switches the low-volume gate on/off and/or changes the default threshold and the
    baseline window, live (no restart). Open trades are not touched - this only stops
    NEW entries (blocked signals are tracked as shadow records). Pins from the
    auto-tuner keep winning over the default threshold for their pair/timeframe."""
    if body.enabled is None and body.threshold is None and body.baseline_days is None and body.metric is None:
        raise HTTPException(400, "nothing to change: send enabled, metric, threshold and/or baseline_days")
    before = _cfg.get_volume_gate()
    try:
        after = _cfg.set_volume_gate(body.enabled, body.threshold, body.baseline_days, body.metric)
    except ValueError as e:
        raise HTTPException(400, str(e))
    changed = any(before[k] != after[k] for k in ("enabled", "metric", "threshold", "baseline_days"))
    if changed:
        await broadcast_event({"type": "config_changed", "key": "volume_gate", "value": None})
    return {"volume_gate": after, "changed": changed}


@app.post("/api/volume-gate/revert")
async def revert_volume_gate_pins():
    """Swaps back to the pinned thresholds from before the last apply/clear (calling it
    again re-applies them)."""
    if not _cfg.revert_volume_thresholds():
        raise HTTPException(409, "Nothing to revert")
    await broadcast_event({"type": "config_changed", "key": "volume_gate", "value": None})
    return _cfg.get_volume_gate()


@app.delete("/api/volume-gate/overrides")
async def clear_volume_gate_pins():
    """Drops every pinned threshold - all pairs/timeframes use the default threshold."""
    _cfg.clear_volume_thresholds()
    await broadcast_event({"type": "config_changed", "key": "volume_gate", "value": None})
    return _cfg.get_volume_gate()


class IndOptIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(3000, ge=300, le=20000)
    trials: int = Field(60, ge=8, le=400)  # parameter sets tried per pair/timeframe


@app.post("/api/indoptim")
async def run_indoptim(body: IndOptIn):
    """Indicator optimizer (same computation as the Discord !indoptim, both call
    signals.run_indicator_optimize()): for every pair/timeframe, backtests `trials`
    parameter sets of the entry indicators (FRAMA, MFI, Andean, UT Bot) with the pair's
    current filter set and reports which settings would have done better, guarded by a
    train/test split, a noise gate and a plateau check. PREVIEW ONLY - nothing is applied
    and no setting changes (the indicator settings are global in the live bot).

    Background job, same contract as /api/tp1sim: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_indicator_optimize
    return _start_sim_job(
        "indoptim",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "trials": body.trials},
        lambda progress: run_indicator_optimize(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress, trials=body.trials),
    )


class AutopsyIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(3000, ge=300, le=20000)
    swing: float = Field(3.0, ge=1.0, le=10.0)  # a reversal = a swing of at least this many ATRs


@app.post("/api/autopsy")
async def run_autopsy_endpoint(body: AutopsyIn):
    """Signal autopsy (same computation as the Discord !autopsy, both call
    signals.run_autopsy()): for every pair/timeframe, what the indicators showed at the
    losing signals and at the reversals no signal caught, and which states are over-
    represented there. MEASUREMENT ONLY - nothing is applied or changed.

    Background job, same contract as /api/tp1sim: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_autopsy
    return _start_sim_job(
        "autopsy",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "swing": body.swing},
        lambda progress: run_autopsy(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress, pivot_atr_mult=body.swing),
    )


class MissedSimIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(3000, ge=300, le=20000)
    swing: float = Field(3.0, ge=1.0, le=10.0)  # a reversal = a swing of at least this many ATRs


@app.post("/api/missedsim")
async def run_missedsim_endpoint(body: MissedSimIn):
    """Missed-reversal structure study (same computation as the Discord !missedsim, both call
    signals.run_missedsim()): do the swings no signal caught share a market structure, checked
    against ordinary bars and a plain bracket trade in the early and the late window?
    MEASUREMENT ONLY - nothing is applied or changed.

    Background job, same contract as /api/autopsy: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_missedsim
    return _start_sim_job(
        "missedsim",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "swing": body.swing},
        lambda progress: run_missedsim(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress, pivot_atr_mult=body.swing),
    )


class HtfSimIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(6000, ge=300, le=20000)
    htf: Optional[str] = None  # candidate HTFs, comma separated ("4h,6h"); default 4h


@app.post("/api/htfsim")
async def run_htfsim_endpoint(body: HtfSimIn):
    """Which HTF should the HTF filter look at (same computation as the Discord !htfsim, both call
    htfsim.run_htfsim()): the current HTF vs candidate HTFs vs the filter off, net PnL in the early
    and the late window per pair/timeframe. MEASUREMENT ONLY - nothing is applied or changed.

    Background job, same contract as /api/autopsy: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    import htfsim
    try:
        candidates = htfsim.parse_candidates(body.htf)
    except ValueError as e:
        raise HTTPException(422, str(e))
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    return _start_sim_job(
        "htfsim",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "htf": ",".join(candidates)},
        lambda progress: htfsim.run_htfsim(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress, candidates=candidates),
    )


class TrailSimIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(9900, ge=300, le=20000)
    slip: Optional[float] = Field(None, ge=0, le=1)  # slippage per trailing fill, % of price (default 0.03)


@app.post("/api/trailsim")
async def run_trailsim_endpoint(body: TrailSimIn):
    """Would a trailing stop after TP1 beat the fixed TP2 (same computation as the Discord !trailsim, both call
    trailsim.run_trailsim()): the taken trades re-played with several ATR trails, net PnL in the early and the
    late window per pair/timeframe. MEASUREMENT ONLY - nothing is applied or changed.

    Background job, same contract as /api/autopsy: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    import trailsim
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    return _start_sim_job(
        "trailsim",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "slip": body.slip},
        lambda progress: trailsim.run_trailsim(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress, slip_pct=body.slip),
    )


class ConfSimIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(9900, ge=300, le=20000)
    delays: Optional[str] = None  # waits, comma separated ("1m,5m,15m"); default all three


@app.post("/api/confsim")
async def run_confsim_endpoint(body: ConfSimIn):
    """Would waiting for the live bar before entering beat entering at the signal close (same computation as the
    Discord !confsim, both call confsim.run_confsim()): the taken trades re-played on the stored 1m/5m/15m candles
    under several entry rules. MEASUREMENT ONLY - nothing is applied or changed.

    Background job, same contract as /api/autopsy: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    import confsim
    try:
        delays = confsim.parse_delays(body.delays)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    return _start_sim_job(
        "confsim",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "delays": delays},
        lambda progress: confsim.run_confsim(
            exchange, scope_tickers, scope_tfs, body.num_bars, progress=progress, delays=delays),
    )


class ScalpSimIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None  # scalping timeframes, comma separated ("5m,15m"); default 5m and 15m
    num_bars: int = Field(9900, ge=600, le=20000)
    fee: Optional[float] = Field(None, ge=0, le=2)    # round-trip fee, % of price (default: the other simulators' fee)
    slip: Optional[float] = Field(None, ge=0, le=1)   # slippage per side, % of price
    family: str = "revert"                            # revert (mean-reversion fades) | trend | all


@app.post("/api/scalpsim")
async def run_scalpsim_endpoint(body: ScalpSimIn):
    """Does a 5m/15m scalping entry logic earn money after fees and slippage (same computation as the Discord
    !scalpsim, both call scalpsim.run_scalpsim()): three entry ideas x three exits per pair/timeframe, net PnL in
    the early and the late window. MEASUREMENT ONLY - nothing is applied or changed.

    Background job, same contract as /api/autopsy: 202 + job now, poll
    GET /api/sim-jobs/{id} for the result. 409 if another simulation is running."""
    import scalpsim
    try:
        tfs = scalpsim.parse_timeframes(body.tf)
    except ValueError as e:
        raise HTTPException(422, str(e))
    if body.family not in scalpsim.FAMILIES:
        raise HTTPException(422, f"family must be one of {', '.join(scalpsim.FAMILIES)}")
    ticker = body.ticker.upper().strip() if body.ticker else None
    scope_tickers = [ticker] if ticker else list(_cfg.TICKERS)
    for t in scope_tickers:
        if t not in _cfg.TICKERS:
            raise HTTPException(404, f"{t} is not a tracked pair")
    exchange = core._exchange_ref
    if exchange is None:
        raise HTTPException(503, "The bot hasn't connected to the exchange yet, try again in a few seconds")
    return _start_sim_job(
        "scalpsim",
        {"ticker": ticker, "tf": ",".join(tfs), "num_bars": body.num_bars, "fee": body.fee, "slip": body.slip,
         "family": body.family},
        lambda progress: scalpsim.run_scalpsim(
            exchange, scope_tickers, tfs, body.num_bars, progress=progress, fee_pct=body.fee, slip_pct=body.slip,
            family=body.family),
    )


@app.get("/api/filter-overrides")
async def get_filter_overrides():
    """Filter sets pinned per ticker/timeframe by the auto-tuner (they win over
    the global toggles), plus when they were applied and the stats that justified each."""
    return _cfg.get_filter_overrides()


class FilterPinIn(BaseModel):
    ticker: str
    tf: str
    filters: Optional[dict] = None  # {filter: bool}; null = drop the pin


@app.post("/api/filter-overrides")
async def pin_filter_override(body: FilterPinIn):
    """Manually pins filters for one ticker/timeframe on top of its current effective
    flags (filters=null drops the pin - allowed even for a pair/timeframe that is no
    longer tracked, so a leftover pin can always be removed)."""
    ticker = body.ticker.upper().strip()
    if body.filters is not None:
        if ticker not in _cfg.TICKERS:
            raise HTTPException(404, f"{ticker} is not a tracked pair")
        if body.tf not in _cfg.TIMEFRAMES:
            raise HTTPException(404, f"{body.tf} is not a tracked timeframe")
    elif body.tf not in _cfg.get_filter_overrides()["active"].get(ticker, {}):
        raise HTTPException(404, f"No pinned filter set for {ticker} {body.tf}")
    if body.filters is not None:
        bad = [k for k, v in body.filters.items() if k not in _cfg.BACKTEST_FILTER_KEYS or not isinstance(v, bool)]
        if bad:
            raise HTTPException(400, f"invalid filters {bad}; allowed: {list(_cfg.BACKTEST_FILTER_KEYS)} with boolean values")
    _cfg.set_filter_override(ticker, body.tf, body.filters)
    await broadcast_event({"type": "config_changed", "key": "filter_overrides", "value": None})
    return _cfg.get_filter_overrides()


@app.post("/api/filter-overrides/revert")
async def revert_filter_overrides():
    """Swaps back to the pinned sets from before the last apply/clear (calling it
    again re-applies them)."""
    if not _cfg.revert_filter_overrides():
        raise HTTPException(409, "Nothing to revert")
    await broadcast_event({"type": "config_changed", "key": "filter_overrides", "value": None})
    return _cfg.get_filter_overrides()


@app.delete("/api/filter-overrides")
async def clear_filter_overrides():
    """Drops every pinned set - all pairs/timeframes fall back to the global toggles."""
    _cfg.clear_filter_overrides()
    await broadcast_event({"type": "config_changed", "key": "filter_overrides", "value": None})
    return _cfg.get_filter_overrides()


@app.get("/api/filter-stats")
async def get_filter_stats(ticker: Optional[str] = None, tf: Optional[str] = None):
    """Live entry-filter funnel counters (filter_stats.py): per track/side, raw
    triggers seen, how many passed every enabled filter, which filters rejected
    the rest and which ones were the ONLY rejecter. Light - in-memory counters,
    no exchange calls. Counting only; nothing here affects entries."""
    ticker = ticker.upper().strip() if ticker else None
    if ticker and ticker not in _cfg.TICKERS:
        raise HTTPException(404, f"{ticker} is not a tracked pair")
    if tf and tf not in _cfg.TIMEFRAMES:
        raise HTTPException(404, f"{tf} is not a tracked timeframe")
    return filter_stats_mod.aggregate(ticker, tf)


@app.post("/api/filter-stats/reset")
async def reset_filter_stats():
    """Starts the funnel counters over (use after changing filters/thresholds)."""
    filter_stats_mod.reset()
    return {"reset": True}


@app.get("/api/sim-jobs/active")
async def get_active_sim_job():
    """The simulation that is running right now (or null) — lets a page that was
    reloaded or re-opened pick up the progress of a job it started earlier."""
    job = sim_jobs.jobs.active()
    return {"job": job.to_dict(include_result=False) if job else None}


@app.get("/api/sim-jobs/{job_id}")
async def get_sim_job(job_id: str):
    """Status/progress of a simulation job; includes `result` once status is "done"."""
    job = sim_jobs.jobs.get(job_id)
    if job is None:
        raise HTTPException(404, "Unknown or expired simulation job")
    return job.to_dict()


@app.delete("/api/sim-jobs/{job_id}")
async def cancel_sim_job(job_id: str):
    """Cancels a running simulation (its worker processes are stopped)."""
    if not sim_jobs.jobs.cancel(job_id):
        raise HTTPException(404, "No running simulation with that id")
    return {"cancelled": True}


@app.get("/api/version")
async def get_version():
    """Running version + whether a newer image has been built on GitHub (checked at most hourly)."""
    return await asyncio.to_thread(app_version.get_info)


@app.get("/api/health")
async def health():
    """Lightweight liveness/readiness probe for Docker/orchestrator healthchecks —
    intentionally has no auth and does no heavy work (no exchange calls, no file I/O)."""
    return {
        "status": "ok",
        "exchange_connected": core._exchange_ref is not None,
        "scanner_running": core.market_scanner.is_running(),
        "last_scan": core.scan_stats.get("last_scan_time"),
    }


@app.get("/api/status")
async def get_status():
    result = {
        "scan_stats": core.scan_stats,
        "market_mode": _cfg.MARKET_MODE,
        "htf_bias": _cfg.HTF_BIAS,
        # 🆕 Why the bot may be quiet: active market shocks (shock_guard) and an
        # active exchange-wallet anomaly (onchain). Empty/None when all is normal.
        "market_shocks": shock_guard.get_active_shocks(),
        "onchain_anomaly": (core._onchain_bias_cache or {}).get("anomaly"),
        "shock_blocks_entries": bool(_cfg.SHOCK_GUARD_BLOCK_ENTRIES),
        "pairs": {},
    }
    for ticker in _cfg.TICKERS:
        result["pairs"][ticker] = {}
        for tf in TIMEFRAMES:
            st = core.state.get(ticker, {}).get(tf, {})
            result["pairs"][ticker][tf] = {
                "a_active_trade": st.get("a_active_trade"),
                "u_active_trade": st.get("u_active_trade"),
                "last_bar_time": st.get("last_bar_time"),
            }
    return result


# =====================================================================
# 📱  ANDROID PUSH — device registration (FCM tokens)
# =====================================================================
class DeviceRegisterIn(BaseModel):
    token: str
    device_name: Optional[str] = None


@app.post("/api/devices/register")
async def register_device(body: DeviceRegisterIn):
    if not body.token or len(body.token) < 20:
        raise HTTPException(400, "Invalid FCM token")
    info = _push.register_device(body.token, body.device_name)
    return {"registered": True, **info}


@app.delete("/api/devices/{token}")
async def unregister_device(token: str):
    ok = _push.unregister_device(unquote(token))
    if not ok:
        raise HTTPException(404, "Device not found")
    return {"unregistered": True}


@app.get("/api/devices")
async def list_devices():
    return {"devices": _cfg.load_devices()}


@app.post("/api/devices/test-push")
async def test_push():
    """Sends a test push to all registered devices — to verify the whole
    pipeline (Firebase credentials on the server → FCM → device) without
    waiting for a real signal. If firebase-credentials.json isn't configured
    on the server, returns skipped='firebase_not_configured' rather than a
    silent "success"."""
    result = await asyncio.to_thread(
        _push.send_push,
        title="MUFCA test push",
        body="If you see this — the full pipeline works: backend → Firebase → your phone.",
        data={"type": "test"},
    )
    return result


# 🆕 REMOVED (dead code cleanup): GET /api/pairs used to sit here,
# returning {"tickers": _cfg.TICKERS}. Nothing calls it — the web
# dashboard gets its pairs list from GET /api/config (config.pairs), and
# the Android client is a thin WebView shell that doesn't hit this
# endpoint directly either. POST/DELETE /api/pairs below (add/remove) are
# both still in real use.


class PairIn(BaseModel):
    ticker: str


@app.post("/api/pairs")
async def add_pair(body: PairIn):
    ticker = body.ticker.upper().strip()
    if "/" not in ticker:
        raise HTTPException(400, "Ticker format: BASE/QUOTE, e.g. DOGE/USDT")
    if ticker in _cfg.TICKERS:
        raise HTTPException(409, f"{ticker} is already tracked")

    exchange = core._exchange_ref
    if exchange is None:
        raise HTTPException(503, "The bot hasn't connected to the exchange yet, try again in a few seconds")

    # 🆕 FIX: unlike Discord's !add, this endpoint never checked that the pair
    # exists on Gate.io — a typo like "FOO/USDT" was persisted to tickers.json
    # and then failed (silently, in the backtest's except) on every scan until
    # someone removed it by hand. Same check as !add.
    try:
        markets = await asyncio.to_thread(exchange.load_markets)
    except Exception as e:
        raise HTTPException(502, f"Could not verify {ticker} on Gate.io: {e}")
    if ticker not in markets:
        raise HTTPException(404, f"Pair {ticker} not found on Gate.io")
    if ticker in _cfg.TICKERS:  # re-check: another request may have added it while we awaited
        raise HTTPException(409, f"{ticker} is already tracked")

    _cfg.TICKERS.append(ticker)
    _cfg.save_tickers(_cfg.TICKERS)
    core.state[ticker] = {tf: make_state() for tf in TIMEFRAMES}
    async with core._tickers_lock:
        core._ensure_locks()

    # 🆕 FIX: a pair added via the web used to be left with an empty history —
    # unlike Discord's !add, which immediately runs backtest_history. An
    # empty history means calculate_combined_tp runs in fallback mode (fixed
    # R:R) until real signals accumulate, which is noticeably worse than
    # adaptive TP/SL.
    from signals import backtest_history
    total = 0
    for tf in TIMEFRAMES:
        try:
            count = await asyncio.to_thread(backtest_history, exchange, ticker, tf, 3000)
            total += count
        except Exception as e:
            logger.error(f"[API] Backtest failed for {ticker} {tf}: {e}", exc_info=True)

    return {"tickers": _cfg.TICKERS, "backtest_signals": total}


@app.delete("/api/pairs/{ticker:path}")
async def remove_pair(ticker: str, purge_history: bool = False):
    """purge_history=true — equivalent to Discord `!delsignals {ticker} yes`
    (all timeframes), executed immediately with no preview/confirmation,
    since this is already a deliberate user action from the web UI (the
    frontend handles the checkbox/confirm before calling this). Default
    (false) — the same behavior as the Discord `!remove` command:
    signals_history.json is left untouched, to preserve the accumulated
    adaptive TP/SL statistics in case the pair comes back."""
    ticker = unquote(ticker).upper().strip()
    if ticker not in _cfg.TICKERS:
        raise HTTPException(404, f"{ticker} is not tracked")
    # same rule as Discord's !remove — and an empty pairs.json would be replaced
    # by the defaults on the next start, resurrecting pairs nobody asked for
    if len(_cfg.TICKERS) == 1:
        raise HTTPException(409, "Cannot remove the last tracked pair")
    _cfg.TICKERS.remove(ticker)
    _cfg.save_tickers(_cfg.TICKERS)
    # 🆕 FIX: the ticker used to be removed from _cfg.TICKERS but left in
    # core.state and core._state_locks — doesn't crash (the scanner iterates
    # over TICKERS, not over state), but the orphaned entry hangs in memory
    # forever and bloats bot_state_snapshot.json. Clean it up right away.
    core.state.pop(ticker, None)
    core._state_locks.pop(ticker, None)
    # 🆕 FIX: this REST endpoint never cleared the derivatives OI baseline
    # or spread history for the removed ticker — only the Discord !remove
    # command did. Re-adding the same ticker (via !add or POST /api/pairs)
    # after removing it through the web UI would silently reuse the stale
    # pre-removal baseline/warm-up instead of starting clean, same class of
    # bug in both places.
    derivatives.clear_ticker_cache(ticker)
    spread.clear_ticker_cache(ticker)
    # Filter pins of a pair that is no longer scanned would otherwise stay in
    # filter_overrides.json forever (and a re-add would inherit them).
    if _cfg.drop_ticker_filter_overrides(ticker):
        await broadcast_event({"type": "config_changed", "key": "filter_overrides", "value": None})
    if _cfg.drop_ticker_volume_thresholds(ticker):
        await broadcast_event({"type": "config_changed", "key": "volume_gate", "value": None})

    purged = 0
    backup_id = None
    if purge_history:
        history = load_signals_history()
        if ticker in history:
            backup_id = history_backup.safe_pre_backup("pre-delete", f"before purging {ticker} history")
            purged = sum(
                len(v.get("long", [])) + len(v.get("short", []))
                for v in history[ticker].values()
            )
            del history[ticker]
            save_signals_history(history)
    # History kept: a trade that was open on the removed pair is no longer tracked (its
    # live state is gone), so close its record honestly as 'cancelled' instead of leaving
    # it 'open' until the next restart.
    cancelled_open = 0 if purge_history else cancel_open_records_for_ticker(ticker)

    return {"tickers": _cfg.TICKERS, "purged_signals": purged, "backup_id": backup_id,
            "cancelled_open": cancelled_open}


# =====================================================================
# 📈  CHART DATA
# =====================================================================
@app.get("/api/pulse")
async def pulse(ticker: Optional[str] = None, tf: str = "1h"):
    """Summary for the top bar: CHOP/trend/suggested leverage for one
    reference pair (defaults to the first tracked pair). Not tied to the
    selection on the Chart tab."""
    ticker = unquote(ticker).upper().strip() if ticker else (_cfg.TICKERS[0] if _cfg.TICKERS else None)
    if not ticker:
        raise HTTPException(404, "No tracked pairs")
    if ticker not in _cfg.TICKERS:
        raise HTTPException(404, f"{ticker} is not tracked")
    if tf not in TIMEFRAMES:
        raise HTTPException(400, f"tf must be one of {TIMEFRAMES}")

    exchange = core._exchange_ref
    if exchange is None:
        raise HTTPException(503, "The bot hasn't connected to the exchange yet, try again in a few seconds")

    # 🆕 Match what the scanner actually uses: bot.py combines on-chain +
    # derivatives bias before calling check_signals() (see market_scanner) —
    # without this, the R:R lamp here could disagree with what really
    # decided whether a trade opened.
    derivatives_bias = None
    if _cfg.DERIVATIVES_ENABLED and _cfg.MARKET_MODE == "futures":
        try:
            derivatives_bias = await derivatives.get_derivatives_bias(exchange, ticker)
        except Exception as e:
            logger.warning(f"[PULSE] derivatives fetch failed for {ticker}: {e}")
    combined_bias = derivatives.combine_biases(core._onchain_bias_cache, derivatives_bias)

    try:
        return await get_market_pulse(exchange, ticker, tf, onchain_bias=combined_bias)
    except ValueError as e:
        raise HTTPException(422, str(e))


@app.get("/api/chart")
async def chart(ticker: str, tf: str, limit: int = 200, track: str = "a"):
    ticker = unquote(ticker).upper().strip()
    if ticker not in _cfg.TICKERS:
        raise HTTPException(404, f"{ticker} is not tracked")
    if tf not in TIMEFRAMES:
        raise HTTPException(400, f"tf must be one of {TIMEFRAMES}")
    if not (20 <= limit <= 2000):
        raise HTTPException(400, "limit must be between 20 and 2000")

    exchange = core._exchange_ref
    if exchange is None:
        raise HTTPException(503, "The bot hasn't connected to the exchange yet, try again in a few seconds")

    st = core.state.get(ticker, {}).get(tf, {})
    if track not in _cfg.TRACKS:
        raise HTTPException(400, f"track must be one of {_cfg.TRACKS}")
    trade_key = f"{track}_active_trade"
    active_trade = st.get(trade_key)
    # 🆕 DIAGNOSTIC: see the matching note in chart_data.get_chart_data() —
    # logs what core.state actually had for this ticker/tf/track at request
    # time, so a future recurrence can be traced end-to-end through the logs.
    logger.info(f"[API_CHART] {ticker} {tf} track={track} ({trade_key}): active_trade={'present' if active_trade else 'None'}")

    try:
        data = await get_chart_data(exchange, ticker, tf, limit=limit, state_snapshot=active_trade)
    except ValueError as e:
        raise HTTPException(422, str(e))
    return data


@app.get("/api/ta")
async def ta(ticker: str, limit: int = 300, tf: str = "1d"):
    """Web "TA" tab: candles (4h / 1d / 1w) + automatic trend lines + the forming pattern (trendlines.py).
    Informational only - nothing in the signal path reads this."""
    ticker = unquote(ticker).upper().strip()
    if ticker not in _cfg.TICKERS:
        raise HTTPException(404, f"{ticker} is not tracked")
    if not (60 <= limit <= 600):
        raise HTTPException(400, "limit must be between 60 and 600")
    if tf not in trendlines.TA_TIMEFRAMES:
        raise HTTPException(400, f"tf must be one of {list(trendlines.TA_TIMEFRAMES)}")

    exchange = core._exchange_ref
    if exchange is None:
        raise HTTPException(503, "The bot hasn't connected to the exchange yet, try again in a few seconds")

    try:
        return await trendlines.get_ta_data(exchange, ticker, _cfg, candles_limit=limit, tf=tf)
    except ValueError as e:
        raise HTTPException(422, str(e))


# =====================================================================
# 📚  SIGNAL HISTORY / WIN RATE
# Same data as Discord's !signals, but as JSON, with a per-track (A/U)
# breakdown that !signals doesn't do (there a+u+sim are all mixed together).
# =====================================================================
def _aggregate_records(records: list) -> Optional[dict]:
    """Aggregates closed signals: win rate, average MFE/MAE/PnL, TP/SL/cancelled
    breakdown. Synthetic (!sim) records are excluded — same as in
    get_signal_stats/calculate_adaptive_tp, they don't reflect real market behavior.
    🆕 FIX BUG-LO008: sl_after_tp1 (TP1 gave profit, the remainder closed at
    the moved SL) is a real closed outcome and is included in the sample and
    in win_rate (win_rate is already computed from the sign of moved_pct, not
    from exit_type, so it was never actually dropped from the sample here);
    shown as a separate counter instead of being lumped in with plain "sl"."""
    closed = [r for r in records if r.get("exit_type") in ("tp", "sl", "sl_after_tp1", "cancelled") and not r.get("synthetic", False)]
    if not closed:
        return None
    wins = sum(1 for r in closed if r.get("moved_pct", 0) > 0)
    tp_hits = sum(1 for r in closed if r["exit_type"] == "tp")
    sl_hits = sum(1 for r in closed if r["exit_type"] == "sl")
    sl_after_tp1_hits = sum(1 for r in closed if r["exit_type"] == "sl_after_tp1")
    cancelled = sum(1 for r in closed if r["exit_type"] == "cancelled")
    mfes = [r.get("max_favorable_pct", 0) for r in closed]
    maes = [r.get("max_adverse_pct", 0) for r in closed]
    pnls = [r.get("moved_pct", 0) for r in closed]
    n = len(closed)
    return {
        "count": n,
        "wins": wins,
        "win_rate": round(wins / n, 3),
        "avg_pnl": round(sum(pnls) / n, 2),
        "avg_mfe": round(sum(mfes) / n, 2),
        "avg_mae": round(sum(maes) / n, 2),
        "tp_hits": tp_hits,
        "sl_hits": sl_hits,
        "sl_after_tp1_hits": sl_after_tp1_hits,
        "cancelled": cancelled,
    }


def _origin_param(origin: str) -> str:
    try:
        return normalize_origin(origin)
    except ValueError as e:
        raise HTTPException(400, str(e))


@app.get("/api/history/summary")
async def history_summary(origin: str = "all"):
    """Win rate/statistics for every ticker/tf/side/track combination that has
    closed signals, plus a grand-total row across all of them.
    origin = all | live | backtest: only stored records of that origin (backtest =
    backtest / backtest_fill / backtest_backfill; see history_tools)."""
    origin = _origin_param(origin)
    history = load_signals_history()
    rows = []
    all_closed_for_total: list = []

    for ticker, tfs in history.items():
        for tf, sides in tfs.items():
            for side in ("long", "short"):
                records = sides.get(side, [])
                by_track: dict = {}
                for r in records:
                    if not record_matches_origin(r, origin):
                        continue
                    by_track.setdefault(r.get("track", "a"), []).append(r)
                for track, recs in by_track.items():
                    agg = _aggregate_records(recs)
                    if agg:
                        rows.append({"ticker": ticker, "tf": tf, "side": side, "track": track, **agg})
                        all_closed_for_total.extend(
                            r for r in recs
                            if r.get("exit_type") in ("tp", "sl", "sl_after_tp1", "cancelled") and not r.get("synthetic", False)
                        )

    rows.sort(key=lambda r: (r["ticker"], r["tf"], r["side"], r["track"]))
    total = _aggregate_records(all_closed_for_total)
    return {"rows": rows, "total": total, "origin": origin}


@app.get("/api/history/records")
async def history_records(ticker: str, tf: str, side: str, track: str = "a", limit: int = 30, origin: str = "all"):
    ticker = unquote(ticker).upper().strip()
    origin = _origin_param(origin)
    side = side.lower()
    if side not in ("long", "short"):
        raise HTTPException(400, "side must be 'long' or 'short'")

    history = load_signals_history()
    records = history.get(ticker, {}).get(tf, {}).get(side, [])
    # 🆕 idx = position in the FULL stored list (records above), not in the
    # filtered/limited slice below. Sent to the frontend so a "delete this
    # row" click can reference the exact record via DELETE
    # /api/history/records, which expects an index into that same full list
    # (see delete_signal_record). We copy each dict (`{**r, ...}`) rather
    # than mutating it in place, so "idx" never gets persisted to
    # signals_history.json if this same object is saved elsewhere later.
    closed = [
        {**r, "idx": i}
        for i, r in enumerate(records)
        if r.get("track") == track and r.get("exit_type") != "open" and record_matches_origin(r, origin)
    ]
    closed = list(reversed(closed[-limit:]))  # newest first
    return {"ticker": ticker, "tf": tf, "side": side, "track": track, "records": closed}


@app.delete("/api/history/records")
async def delete_history_record(ticker: str, tf: str, side: str, idx: int, track: str = "a",
                                timestamp: Optional[str] = None, entry: Optional[float] = None):
    """Deletes a single closed-trade record from signals_history.json —
    used by the History tab's per-row delete button to clean up duplicate or
    junk entries (e.g. left behind by re-running a backfill after
    a parameter change)."""
    ticker = unquote(ticker).upper().strip()
    side = side.lower()
    if side not in ("long", "short"):
        raise HTTPException(400, "side must be 'long' or 'short'")

    # timestamp/entry (sent by the History tab) fingerprint the row the user
    # actually clicked: if the list shifted since it was loaded (a deletion in
    # another tab/!delsignals), the index may now point at a different record
    # of the same track — refuse instead of deleting the wrong one.
    ok = delete_signal_record(ticker, tf, side, idx, track=track,
                              expected_timestamp=timestamp, expected_entry=entry)
    if not ok:
        raise HTTPException(404, "Record not found (it may have already been deleted or the list changed — reload and try again)")
    return {"deleted": True}


# =====================================================================
# 💾  BACKUPS OF signals_history.json + HISTORY AUDIT (web "Backup" tab)
# Discord twins: !backup / !backups / !restore, !btaudit / !btfill.
# =====================================================================
class BackupCreateIn(BaseModel):
    label: str = Field("", max_length=200)


class BackupRestoreIn(BaseModel):
    ticker: Optional[str] = None   # omit = restore everything
    tf: Optional[str] = None       # needs a ticker


def _backup_error(e: Exception) -> HTTPException:
    msg = str(e)
    return HTTPException(404 if "not found" in msg.lower() else 400, msg)


@app.get("/api/backups")
async def get_backups():
    """Saved backups (newest first), the settings that govern them, and what the
    history holds right now (to compare against)."""
    return {
        "backups": history_backup.list_backups(),
        "dir": _cfg.HISTORY_BACKUP_DIR,
        "keep_auto": _cfg.HISTORY_BACKUP_KEEP_AUTO,
        "interval_hours": _cfg.HISTORY_BACKUP_INTERVAL_HOURS,
        "current": history_backup.current_counts(),
    }


@app.post("/api/backups")
async def create_backup(body: BackupCreateIn):
    """Takes a manual backup of the history as it is right now (never deleted automatically)."""
    try:
        return history_backup.create_backup("manual", body.label)
    except history_backup.BackupError as e:
        raise _backup_error(e)


@app.get("/api/backups/{backup_id}")
async def get_backup_detail(backup_id: str):
    """Records per pair/timeframe/side: in this backup vs in the history now."""
    try:
        return history_backup.backup_detail(backup_id)
    except history_backup.BackupError as e:
        raise _backup_error(e)


@app.get("/api/backups/{backup_id}/download")
async def download_backup(backup_id: str):
    """The raw backup file - an off-box copy (the backups live on the same volume as the history)."""
    try:
        data = history_backup.read_backup_bytes(backup_id)
    except history_backup.BackupError as e:
        raise _backup_error(e)
    return Response(
        content=data, media_type="application/json",
        headers={"Content-Disposition": f'attachment; filename="mufca-history-{backup_id}.json"'},
    )


@app.get("/api/db-export/{name}")
async def export_database(name: str):
    """A consistent snapshot of mufca.db or candles.db for offline testing (the push-device
    tokens are stripped from mufca.db). Backup tab -> "Export databases"."""
    try:
        path, filename = await asyncio.to_thread(db_export.export_snapshot, name)
    except db_export.ExportError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return FileResponse(
        path, media_type="application/octet-stream", filename=filename,
        background=BackgroundTask(db_export.cleanup, path),
    )


@app.post("/api/backups/{backup_id}/restore")
async def restore_backup(backup_id: str, body: BackupRestoreIn):
    """Replaces the stored history with this backup (everything, or one pair /
    pair+timeframe). Open trades are left exactly as they are. A "pre-restore"
    safety backup of the current history is taken first, so this can be undone."""
    ticker = unquote(body.ticker).upper().strip() if body.ticker else None
    tf = body.tf.strip() if body.tf else None
    try:
        result = history_backup.restore_backup(backup_id, ticker, tf)
    except history_backup.BackupError as e:
        raise _backup_error(e)
    await broadcast_event({"type": "history_changed"})
    return result


@app.delete("/api/backups/{backup_id}")
async def delete_backup(backup_id: str):
    try:
        history_backup.delete_backup(backup_id)
    except history_backup.BackupError as e:
        raise _backup_error(e)
    return {"deleted": True}


@app.get("/api/history/sources")
async def get_history_sources():
    """How many stored records are real (live), backtest, backtest_fill/backfill or
    synthetic - overall, per pair/timeframe/side, and how each was decided
    (history_tools.classify_record_source). Read-only."""
    return history_tools.source_summary(load_signals_history())


@app.post("/api/history/sources/tag")
async def tag_history_sources():
    """Writes the inferred "source" into every record that has none yet, so the
    origin of old records stays known whatever the code does later. Changes
    nothing else. A "pre-tag" safety backup is taken first."""
    try:
        pre = history_backup.create_backup("pre-tag", "before tagging record sources")
    except history_backup.BackupError as e:
        raise HTTPException(500, f"Safety backup failed, nothing changed: {e}")
    history = load_signals_history()
    result = history_tools.tag_sources(history)
    if result["tagged"]:
        save_signals_history(history)
    return {**result, "backup_id": pre["id"]}


@app.get("/api/history/duplicates")
async def get_history_duplicates():
    """Records an audit ADDED (backtest_fill / backtest_backfill) although the history
    already held the same signal. Read-only preview for the Backup tab."""
    return history_tools.count_added_duplicates(load_signals_history())


@app.post("/api/history/duplicates/remove")
async def remove_history_duplicates():
    """Removes those duplicate audit additions (never the original record). A
    "pre-dedupe" safety backup is taken first; if it fails nothing is changed."""
    try:
        pre = history_backup.create_backup("pre-dedupe", "before removing duplicate audit additions")
    except history_backup.BackupError as e:
        raise HTTPException(500, f"Safety backup failed, nothing changed: {e}")
    history = load_signals_history()
    removed = history_tools.remove_added_duplicates(history)
    if removed:
        save_signals_history(history)
        await broadcast_event({"type": "history_changed"})
    return {"removed": removed, "backup_id": pre["id"]}


@app.get("/api/history/order")
async def get_history_order():
    """Side lists of the history that are not in date order. Read-only preview."""
    return history_tools.count_unsorted(load_signals_history())


@app.post("/api/history/order/sort")
async def sort_history_order():
    """Sorts every side list by date (oldest first). Only reorders; a "pre-sort" safety
    backup is taken first and if it fails nothing is changed."""
    try:
        pre = history_backup.create_backup("pre-sort", "before sorting the history by date")
    except history_backup.BackupError as e:
        raise HTTPException(500, f"Safety backup failed, nothing changed: {e}")
    history = load_signals_history()
    changed = history_tools.sort_history(history)
    if changed:
        save_signals_history(history)
        await broadcast_event({"type": "history_changed"})
    return {"sorted": changed, "backup_id": pre["id"]}


class ReconcileIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(6000, ge=300, le=20000)
    tolerance_bars: int = Field(2, ge=1, le=6)


@app.post("/api/history/reconcile")
async def run_reconcile(body: ReconcileIn):
    """Audit: replays the CURRENT signal logic over real history and compares every
    simulated signal with the stored history (same computation as the Discord
    !btaudit, both call signals.run_history_reconcile()). Writes nothing. The
    result lists, per pair/timeframe/side/track, what matched, what is missing
    inside the stored window (fill candidates), what is older than it (backfill
    candidates) and which stored records the backtest does not reproduce.

    Background job, same contract as /api/tp1sim: 202 + job now, poll
    GET /api/sim-jobs/{id}. Apply the result with POST /api/history/reconcile/apply."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_history_reconcile
    return _start_sim_job(
        "reconcile",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "tolerance_bars": body.tolerance_bars},
        lambda progress: run_history_reconcile(
            exchange, scope_tickers, scope_tfs, body.num_bars, body.tolerance_bars, progress=progress),
    )


class RawFillIn(BaseModel):
    ticker: Optional[str] = None
    tf: Optional[str] = None
    num_bars: int = Field(6000, ge=300, le=20000)
    apply: bool = False      # False = report only, nothing is written


@app.post("/api/history/rawfill")
async def run_rawfill(body: RawFillIn):
    """Gives the STORED backtest-origin records (the bootstrap backtest and the audit's
    fill/backfill additions) raw_mfe_pct / raw_mae_pct, computed from the real bars that
    followed each entry - same computation as the Discord !rawfill, both call
    signals.run_raw_outcome_fill(). New backtest records already get these fields when
    they are created.

    apply=false only reports what would be filled. apply=true takes a "pre-rawfill" safety
    backup (nothing is changed if that fails) and then writes ONLY raw_mfe_pct /
    raw_mae_pct, only where missing; live records and the fields adaptive TP/SL reads
    (max_favorable_pct / max_adverse_pct) are never touched.

    Background job, same contract as /api/history/reconcile: 202 + job now, poll
    GET /api/sim-jobs/{id}."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_raw_outcome_fill

    async def _run(progress):
        result = await run_raw_outcome_fill(
            exchange, scope_tickers, scope_tfs, body.num_bars, body.apply, progress=progress)
        if result["applied"]:
            await broadcast_event({"type": "history_changed"})
        return result

    return _start_sim_job(
        "rawfill",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "apply": body.apply},
        _run,
    )


@app.post("/api/history/compfill")
async def run_compfill(body: RawFillIn):
    """Gives the STORED backtest-origin records confidence_components (relative_strength /
    volume_profile ...), so Insights -> Components -> Backtest only has rows to analyse.
    Same computation as the Discord !compfill, both call signals.run_components_fill().

    Replays the CURRENT logic over real history (like /api/compsim) and gives each stored
    backtest record the components of the simulated signal at the same bar; a record the
    current logic no longer produces stays empty. apply=false only reports. apply=true
    takes a "pre-compfill" safety backup (nothing is changed if that fails) and then writes
    ONLY confidence_components, only where missing; live records and the fields adaptive
    TP/SL reads are never touched.

    Background job, same contract as /api/history/rawfill: 202 + job now, poll
    GET /api/sim-jobs/{id}."""
    exchange, scope_tickers, scope_tfs = _sim_scope(body.ticker, body.tf)
    from signals import run_components_fill

    async def _run(progress):
        result = await run_components_fill(
            exchange, scope_tickers, scope_tfs, body.num_bars, body.apply, progress=progress)
        if result["applied"]:
            await broadcast_event({"type": "history_changed"})
        return result

    return _start_sim_job(
        "compfill",
        {"ticker": body.ticker, "tf": body.tf, "num_bars": body.num_bars, "apply": body.apply},
        _run,
    )


class ReconcileApplyIn(BaseModel):
    apply_id: str
    fill: bool = False       # add the signals missing INSIDE the stored window
    backfill: bool = False   # add the signals older than the oldest stored record
    prune: bool = False      # remove the stale backtest records (done first)


@app.post("/api/history/reconcile/apply")
async def apply_reconcile(body: ReconcileApplyIn):
    """Applies the audit `apply_id` to the history: adds the missed/older signals and/or
    (prune) removes the stale backtest records first. Live records are never removed. A
    "pre-fill"/"pre-backfill"/"pre-prune" safety backup is taken first, and each side list stays within the stored-history limit
    (signal_history_keep) - the newest signals go in first when it does not fit."""
    from signals import apply_history_reconcile
    try:
        result = apply_history_reconcile(body.apply_id, body.fill, body.backfill, body.prune)
    except ValueError as e:
        raise HTTPException(409, str(e))
    except history_backup.BackupError as e:
        raise HTTPException(500, f"Safety backup failed, nothing changed: {e}")
    if result["added"] or result["pruned"]:
        await broadcast_event({"type": "history_changed"})
    return result


# =====================================================================
# ⚙️  CONFIG — get all settings + set one at a time, logic 1-to-1 with the
# Discord commands.
# =====================================================================
@app.get("/api/config")
async def get_config():
    return {
        "mode": _cfg.MARKET_MODE,
        "htf_bias": _cfg.HTF_BIAS,
        "htf_by_tf": dict(_cfg.HTF_BY_TF),
        "ut_heikin_ashi": _cfg.UT_HEIKIN_ASHI,
        "tp1_sl_mode": _cfg.TP1_SL_MODE,
        "intrabar_check_enabled": _cfg.INTRABAR_CHECK_ENABLED,
        "scan_schedule": _scan_schedule_view(),
        "testnet_trading_enabled": _cfg.TESTNET_TRADING_ENABLED,
        "testnet_has_keys": testnet_trader.has_keys(),
        "ai_filter": _cfg.ai_filter_settings(),
        "ai_timeout_options": list(_cfg.AI_TIMEOUT_OPTIONS),
        "entry_block": dict(_cfg.ENTRY_BLOCK),
        "entry_block_overrides": _cfg.entry_block_overrides_copy(),
        "volume_gate": _cfg.get_volume_gate(),
        "discord_notifications_enabled": _cfg.DISCORD_NOTIFICATIONS_ENABLED,
        "shock_guard_block_entries": _cfg.SHOCK_GUARD_BLOCK_ENTRIES,
        "system_alerts_enabled": _cfg.SYSTEM_ALERTS_ENABLED,
        "scan_interval_seconds": _cfg.SCAN_INTERVAL_SECONDS,
        "scan_interval_options": list(_cfg.SCAN_INTERVAL_OPTIONS),
        "onchain_interval_seconds": _cfg.ONCHAIN_CACHE_TTL,
        "onchain_interval_options": list(_cfg.ONCHAIN_INTERVAL_OPTIONS),
        "derivatives_enabled": _cfg.DERIVATIVES_ENABLED,
        "derivatives_interval_seconds": _cfg.DERIVATIVES_CACHE_TTL,
        "derivatives_interval_options": list(_cfg.DERIVATIVES_INTERVAL_OPTIONS),
        "chop_threshold": CHOP_THRESHOLD,
        "hurst_window": _cfg.HURST_WINDOW,
        "hurst_bias_correction": _cfg.HURST_BIAS_CORRECTION,
        "hurst_min_deviation": _cfg.HURST_MIN_DEVIATION,
        "hurst_mode": _cfg.HURST_MODE,
        "filter_overrides": _cfg.get_filter_overrides(),
        "filter_toggles": _current_filter_toggles(),  # single source of truth — was a separately hand-maintained dict here, which is exactly how "spread" got left out
        "tp_config": {
            "use_safe_tp": _cfg.USE_SAFE_TP,
            "tp_percentile": _cfg.TP_PERCENTILE,
            "safe_tp_percentile": _cfg.SAFE_TP_PERCENTILE,
            "signal_history_limit": _cfg.SIGNAL_HISTORY_LIMIT,
            "signal_history_keep": _cfg.SIGNAL_HISTORY_KEEP,
            "signal_history_keep_effective": _cfg.history_keep(),
            "min_tp_pct": _cfg.MIN_TP_PCT,
            "max_tp_pct": _cfg.MAX_TP_PCT,
            "max_hold_bars": _cfg.MAX_HOLD_BARS,
        },
        "trade_params": {
            "target_risk_dep": _cfg.TARGET_RISK_DEP,
            "max_hold_bars": _cfg.MAX_HOLD_BARS,
            "max_allowed_lev": _cfg.MAX_ALLOWED_LEV,
            "target_risk_dep_bounds": list(_cfg.TARGET_RISK_DEP_BOUNDS),
            "max_hold_bars_bounds": list(_cfg.MAX_HOLD_BARS_BOUNDS),
        },
        "indicators": {
            "frama_len": _cfg.FRAMA_LEN,
            "frama_mult": _cfg.FRAMA_MULT,
            "mfi_len": _cfg.MFI_LEN,
            "mfi_training": _cfg.MFI_TRAINING,
            "and_len": _cfg.AND_LEN,
            "and_sig_len": _cfg.AND_SIG_LEN,
            "lookback": _cfg.LOOKBACK,
            "ut_sensitivity": _cfg.UT_SENSITIVITY,
            "ut_period": _cfg.UT_PERIOD,
            "bb_period": _cfg.BB_PERIOD,
            "bb_stddev": _cfg.BB_STDDEV,
            "sr_pivot_window": _cfg.SR_PIVOT_WINDOW,
            "sr_max_levels": _cfg.SR_MAX_LEVELS,
        },
        "volume_profile": {
            "enabled": _cfg.VP_ENABLED,
            "bins": _cfg.VP_BINS,
            "lookback": _cfg.VP_LOOKBACK,
            "value_area_pct": _cfg.VP_VALUE_AREA_PCT,
            "show_histogram": _cfg.VP_SHOW_HISTOGRAM,
            "histogram_side": _cfg.VP_HISTOGRAM_SIDE,
        },
        "zones": {
            "enabled": _cfg.ZONE_ENABLED,
            "atr_period": _cfg.ZONE_ATR_PERIOD,
            "lookback": _cfg.ZONE_LOOKBACK,
            "base_bars": _cfg.ZONE_BASE_BARS,
            "impulse_bars": _cfg.ZONE_IMPULSE_BARS,
            "max_zones": _cfg.ZONE_MAX_ZONES,
            "max_base_atr": _cfg.ZONE_MAX_BASE_ATR,
            "min_displacement_atr": _cfg.ZONE_MIN_DISPLACEMENT_ATR,
            "min_volume_ratio": _cfg.ZONE_MIN_VOLUME_RATIO,
        },
        "smc_overlay": _smc_overlay_settings(),
        "nwe": _nwe_settings(),
        "supertrend": _supertrend_settings(),
        "rsi": _rsi_settings(),
        "colors": _cfg.CHART_COLORS,
        "timeframes": TIMEFRAMES,
        "pairs": _cfg.TICKERS,
    }


def _any_active_trades() -> bool:
    """True if any ticker/tf/track has an open position. Shared implementation lives in bot.py so the Discord !mode/!htf
    commands apply the very same guard (see core.any_active_trades)."""
    return core.any_active_trades()


async def _reset_states_after_regime_change():
    """Same as what !mode/!htf do after a regime change — shared
    implementation in bot.py (core.reset_states_after_regime_change)."""
    await core.reset_states_after_regime_change()


class ModeIn(BaseModel):
    mode: str


@app.post("/api/config/mode")
async def set_mode(body: ModeIn):
    new_mode = body.mode.lower()
    if new_mode not in ("spot", "futures"):
        raise HTTPException(400, "mode must be 'spot' or 'futures'")
    if new_mode == _cfg.MARKET_MODE:
        return {"mode": _cfg.MARKET_MODE, "changed": False}
    # 🆕 FIX (external review, P2): see _any_active_trades' docstring —
    # switching mode used to silently wipe any open position's tracking
    # state. Reject instead; the person can close/wait out the trade first.
    if _any_active_trades():
        raise HTTPException(409, "Cannot switch market mode while a trade is open on any pair/timeframe/track. Wait for it to close first.")

    _cfg.MARKET_MODE = new_mode
    save_mode(_cfg.MARKET_MODE)

    # 🆕 FIX (external review, P2/P3): the old exchange object was never
    # closed here — just replaced — leaking its underlying HTTP
    # session/connection pool. ccxt's sync client's close() is itself
    # synchronous; run it off the event loop for consistency with every
    # other exchange call in this codebase (asyncio.to_thread(...)), and
    # don't let a close failure (e.g. already-closed session) block the
    # actual mode switch.
    old_exchange = core._exchange_ref
    if _cfg.MARKET_MODE == "futures":
        core._exchange_ref = ccxt.gate({"enableRateLimit": True, "options": {"defaultType": "swap"}})
    else:
        core._exchange_ref = ccxt.gate({"enableRateLimit": True})
    if old_exchange is not None:
        try:
            await asyncio.to_thread(old_exchange.close)
        except Exception as e:
            logger.warning(f"[MODE] Failed to close old exchange session: {e}")

    await _reset_states_after_regime_change()
    await broadcast_event({"type": "config_changed", "key": "mode", "value": _cfg.MARKET_MODE})
    return {"mode": _cfg.MARKET_MODE, "changed": True}


class HtfIn(BaseModel):
    htf: Optional[str] = None  # a supported HTF; with `tf`, null / "default" removes that timeframe's own HTF
    tf: Optional[str] = None   # set -> this trading timeframe gets its own HTF; unset -> the global HTF


@app.post("/api/config/htf")
async def set_htf(body: HtfIn):
    valid_htfs = _cfg.HTF_VALID
    new_htf = (body.htf or "").lower()

    if body.tf:  # per-timeframe HTF: only this timeframe's states / trades are involved
        tf = body.tf.lower()
        if tf not in TIMEFRAMES:
            raise HTTPException(400, f"tf must be one of {tuple(TIMEFRAMES)}")
        clearing = new_htf in ("", "default", "global")
        if not clearing and not _cfg.htf_valid_for(tf, new_htf):
            raise HTTPException(400, f"htf for {tf} must be one of {valid_htfs} and longer than {tf}")
        had_own = tf in _cfg.HTF_BY_TF
        if (clearing and not had_own) or (not clearing and _cfg.HTF_BY_TF.get(tf) == new_htf):
            return {"htf_bias": _cfg.HTF_BIAS, "htf_by_tf": dict(_cfg.HTF_BY_TF), "changed": False}
        if core.any_active_trades(tf):
            raise HTTPException(409, f"Cannot change the HTF of {tf} while a trade is open on it. Wait for it to close first.")
        if clearing:
            _cfg.HTF_BY_TF.pop(tf, None)
        else:
            _cfg.HTF_BY_TF[tf] = new_htf
        save_htf_by_tf(_cfg.HTF_BY_TF)
        clear_htf_cache()
        await core.reset_states_after_regime_change([tf])
        await broadcast_event({"type": "config_changed", "key": "htf", "value": _cfg.HTF_BIAS})
        return {"htf_bias": _cfg.HTF_BIAS, "htf_by_tf": dict(_cfg.HTF_BY_TF), "changed": True}

    if new_htf not in valid_htfs:
        raise HTTPException(400, f"htf must be one of {valid_htfs}")
    if new_htf == _cfg.HTF_BIAS:
        return {"htf_bias": _cfg.HTF_BIAS, "htf_by_tf": dict(_cfg.HTF_BY_TF), "changed": False}
    if _any_active_trades():
        raise HTTPException(409, "Cannot change HTF timeframe while a trade is open on any pair/timeframe/track. Wait for it to close first.")

    _cfg.HTF_BIAS = new_htf
    save_htf(_cfg.HTF_BIAS)
    clear_htf_cache()
    await _reset_states_after_regime_change()
    await broadcast_event({"type": "config_changed", "key": "htf", "value": _cfg.HTF_BIAS})
    return {"htf_bias": _cfg.HTF_BIAS, "htf_by_tf": dict(_cfg.HTF_BY_TF), "changed": True}


class Tp1SlModeIn(BaseModel):
    tp1_sl_mode: str


@app.post("/api/config/tp1-sl-mode")
async def set_tp1_sl_mode(body: Tp1SlModeIn):
    """SL-move mode after TP1 — one of config.TP1_SL_MODE_FRACTIONS'
    keys: 'breakeven' (SL = entry), 'quarter_tp1' (1/4 of the way to TP1),
    'half_tp1' (halfway to TP1), or 'three_quarter_tp1' (3/4 of the way).
    Applied immediately, no container restart needed — bot.py's
    _tp1_moved_sl() reads _cfg.TP1_SL_FRACTION on every TP1 hit."""
    new_mode = body.tp1_sl_mode.lower()
    if new_mode not in _cfg.TP1_SL_MODE_FRACTIONS:
        raise HTTPException(400, f"tp1_sl_mode must be one of {list(_cfg.TP1_SL_MODE_FRACTIONS)}")
    if new_mode == _cfg.TP1_SL_MODE:
        return {"tp1_sl_mode": _cfg.TP1_SL_MODE, "changed": False}

    _cfg.TP1_SL_MODE = new_mode
    # 🆕 FIX (external review, TP1-mode comparison): _tp1_moved_sl() now
    # reads TP1_SL_FRACTION, not TP1_SL_MODE directly — this used to only
    # update TP1_SL_MODE at runtime, so the label would change but the
    # actual SL math wouldn't move until the next container restart
    # re-evaluated TP1_SL_FRACTION = TP1_SL_MODE_FRACTIONS[TP1_SL_MODE] at
    # module load time. Both must be kept in sync here.
    _cfg.TP1_SL_FRACTION = _cfg.TP1_SL_MODE_FRACTIONS[new_mode]
    save_tp1_sl_mode(_cfg.TP1_SL_MODE)
    await broadcast_event({"type": "config_changed", "key": "tp1_sl_mode", "value": _cfg.TP1_SL_MODE})
    return {"tp1_sl_mode": _cfg.TP1_SL_MODE, "changed": True}


class DiscordNotificationsIn(BaseModel):
    enabled: bool


@app.post("/api/config/discord-notifications")
async def set_discord_notifications(body: DiscordNotificationsIn):
    """Turns sending signal/TP1 notifications to the Discord channel on/off.
    The Discord gateway stays connected (commands like !status keep working) —
    only the channel message sends themselves are disabled. The scanner, web
    dashboard, WebSocket, and Android push are completely unaffected."""
    if body.enabled == _cfg.DISCORD_NOTIFICATIONS_ENABLED:
        return {"discord_notifications_enabled": _cfg.DISCORD_NOTIFICATIONS_ENABLED, "changed": False}

    _cfg.DISCORD_NOTIFICATIONS_ENABLED = body.enabled
    save_discord_notifications_enabled(_cfg.DISCORD_NOTIFICATIONS_ENABLED)
    await broadcast_event({
        "type": "config_changed",
        "key": "discord_notifications_enabled",
        "value": _cfg.DISCORD_NOTIFICATIONS_ENABLED,
    })
    return {"discord_notifications_enabled": _cfg.DISCORD_NOTIFICATIONS_ENABLED, "changed": True}


class ShockGuardBlockIn(BaseModel):
    enabled: bool


@app.post("/api/config/shock-guard-block")
async def set_shock_guard_block(body: ShockGuardBlockIn):
    """Turns "block new entries during a market shock" on/off. Off = shocks
    only raise an alert and a dashboard banner. Takes effect on the next scan;
    already open positions are not touched."""
    if body.enabled == _cfg.SHOCK_GUARD_BLOCK_ENTRIES:
        return {"shock_guard_block_entries": _cfg.SHOCK_GUARD_BLOCK_ENTRIES, "changed": False}

    _cfg.SHOCK_GUARD_BLOCK_ENTRIES = body.enabled
    save_shock_guard_block_entries(_cfg.SHOCK_GUARD_BLOCK_ENTRIES)
    await broadcast_event({
        "type": "config_changed",
        "key": "shock_guard_block_entries",
        "value": _cfg.SHOCK_GUARD_BLOCK_ENTRIES,
    })
    return {"shock_guard_block_entries": _cfg.SHOCK_GUARD_BLOCK_ENTRIES, "changed": True}


class SystemAlertsIn(BaseModel):
    enabled: bool


@app.post("/api/config/system-alerts")
async def set_system_alerts(body: SystemAlertsIn):
    """Turns Discord + push delivery of market-shock / abnormal on-chain alerts
    on/off. Off = the condition is still shown in the web Status tab banner,
    just no Discord message and no push. Signal / TP1 notifications are not
    affected. Takes effect immediately."""
    if body.enabled == _cfg.SYSTEM_ALERTS_ENABLED:
        return {"system_alerts_enabled": _cfg.SYSTEM_ALERTS_ENABLED, "changed": False}

    _cfg.SYSTEM_ALERTS_ENABLED = body.enabled
    save_system_alerts_enabled(_cfg.SYSTEM_ALERTS_ENABLED)
    await broadcast_event({
        "type": "config_changed",
        "key": "system_alerts_enabled",
        "value": _cfg.SYSTEM_ALERTS_ENABLED,
    })
    return {"system_alerts_enabled": _cfg.SYSTEM_ALERTS_ENABLED, "changed": True}


class ScanIntervalIn(BaseModel):
    seconds: int


@app.post("/api/config/scan-interval")
async def set_scan_interval(body: ScanIntervalIn):
    """Changes the scanner interval live, without a container restart — see
    bot.set_scan_interval() / discord.ext.tasks.Loop.change_interval()."""
    if body.seconds not in _cfg.SCAN_INTERVAL_OPTIONS:
        raise HTTPException(400, f"seconds must be one of {_cfg.SCAN_INTERVAL_OPTIONS}")
    if body.seconds == _cfg.SCAN_INTERVAL_SECONDS:
        return {"scan_interval_seconds": _cfg.SCAN_INTERVAL_SECONDS, "changed": False}

    core.set_scan_interval(body.seconds)
    await broadcast_event({"type": "config_changed", "key": "scan_interval_seconds", "value": _cfg.SCAN_INTERVAL_SECONDS})
    return {"scan_interval_seconds": _cfg.SCAN_INTERVAL_SECONDS, "changed": True}


class OnchainIntervalIn(BaseModel):
    seconds: int


@app.post("/api/config/onchain-interval")
async def set_onchain_interval(body: OnchainIntervalIn):
    """Changes the on-chain data refresh interval (Etherscan/CoinGecko) live,
    without a container restart — see bot.set_onchain_interval()."""
    if body.seconds not in _cfg.ONCHAIN_INTERVAL_OPTIONS:
        raise HTTPException(400, f"seconds must be one of {_cfg.ONCHAIN_INTERVAL_OPTIONS}")
    if body.seconds == _cfg.ONCHAIN_CACHE_TTL:
        return {"onchain_interval_seconds": _cfg.ONCHAIN_CACHE_TTL, "changed": False}

    core.set_onchain_interval(body.seconds)
    await broadcast_event({"type": "config_changed", "key": "onchain_interval_seconds", "value": _cfg.ONCHAIN_CACHE_TTL})
    return {"onchain_interval_seconds": _cfg.ONCHAIN_CACHE_TTL, "changed": True}


class DerivativesEnabledIn(BaseModel):
    enabled: bool


@app.post("/api/config/derivatives-enabled")
async def set_derivatives_enabled(body: DerivativesEnabledIn):
    """Turns the funding-rate/open-interest bias on or off. Only has any
    effect in Futures mode — in Spot mode the bot never fetches it
    regardless of this flag (see derivatives.get_derivatives_bias)."""
    if body.enabled == _cfg.DERIVATIVES_ENABLED:
        return {"derivatives_enabled": _cfg.DERIVATIVES_ENABLED, "changed": False}

    _cfg.DERIVATIVES_ENABLED = body.enabled
    _cfg.save_derivatives_enabled(_cfg.DERIVATIVES_ENABLED)
    await broadcast_event({"type": "config_changed", "key": "derivatives_enabled", "value": _cfg.DERIVATIVES_ENABLED})
    return {"derivatives_enabled": _cfg.DERIVATIVES_ENABLED, "changed": True}


class DerivativesIntervalIn(BaseModel):
    seconds: int


@app.post("/api/config/derivatives-interval")
async def set_derivatives_interval(body: DerivativesIntervalIn):
    """Changes the funding-rate/open-interest refresh interval live, without
    a container restart — same pattern as scan/on-chain intervals."""
    if body.seconds not in _cfg.DERIVATIVES_INTERVAL_OPTIONS:
        raise HTTPException(400, f"seconds must be one of {_cfg.DERIVATIVES_INTERVAL_OPTIONS}")
    if body.seconds == _cfg.DERIVATIVES_CACHE_TTL:
        return {"derivatives_interval_seconds": _cfg.DERIVATIVES_CACHE_TTL, "changed": False}

    _cfg.DERIVATIVES_CACHE_TTL = body.seconds
    _cfg.save_derivatives_interval(body.seconds)
    await broadcast_event({"type": "config_changed", "key": "derivatives_interval_seconds", "value": _cfg.DERIVATIVES_CACHE_TTL})
    return {"derivatives_interval_seconds": _cfg.DERIVATIVES_CACHE_TTL, "changed": True}


class TestnetTradingIn(BaseModel):
    enabled: bool


@app.get("/api/testnet")
async def get_testnet():
    """Header switch state, margin per trade, totals and the latest mirrored testnet trades (Testnet tab)."""
    return {**testnet_trader.status(), "records": testnet_trader.list_records(100),
            "open_check": await testnet_trader.live_check()}


@app.post("/api/config/testnet-trading")
async def set_testnet_trading(body: TestnetTradingIn):
    """Header switch for the Gate TESTNET mirror (see testnet_trader.py). Turning it ON needs the testnet keys
    in the container environment. OFF stops NEW testnet trades only; open ones are still managed until they
    close. The margin is set per pair (/api/config/testnet-pair); the leverage is the signal's recommended one."""
    if body.enabled and not testnet_trader.has_keys():
        raise HTTPException(409, f"{testnet_trader.ENV_KEY} / {testnet_trader.ENV_SECRET} are not set in the container environment")
    changed = body.enabled != _cfg.TESTNET_TRADING_ENABLED
    if changed:
        _cfg.TESTNET_TRADING_ENABLED = body.enabled
        _cfg.save_testnet_trading(body.enabled)
        logger.info(f"[TESTNET] trading {'ON' if body.enabled else 'OFF'}")
        await broadcast_event({"type": "config_changed", "key": "testnet_trading", "value": {"enabled": body.enabled}})
    return {"testnet_trading_enabled": body.enabled, "changed": changed}


class TestnetPairIn(BaseModel):
    ticker: str
    margin_usdt: float = Field(..., ge=0, le=_cfg.TESTNET_MARGIN_MAX)   # 0 = this pair is not traded


@app.post("/api/config/testnet-pair")
async def set_testnet_pair(body: TestnetPairIn):
    """Margin per trade of one pair on the testnet; 0 = the pair is not traded (the header switch must be ON too).
    Open trades are still managed either way."""
    if body.ticker not in _cfg.TICKERS:
        raise HTTPException(404, f"{body.ticker} is not a tracked pair")
    m = float(body.margin_usdt)
    if 0 < m < _cfg.TESTNET_MARGIN_MIN:
        raise HTTPException(422, f"margin must be 0 (off) or {_cfg.TESTNET_MARGIN_MIN:g}..{_cfg.TESTNET_MARGIN_MAX:g} USDT")
    _cfg.TESTNET_PAIRS[body.ticker] = m
    _cfg.save_testnet_trading(_cfg.TESTNET_TRADING_ENABLED)
    logger.info(f"[TESTNET] {body.ticker}: margin {m:g} USDT" + (" (not traded)" if m == 0 else ""))
    await broadcast_event({"type": "config_changed", "key": "testnet_pair", "value": {"ticker": body.ticker, "margin_usdt": m}})
    return {"ticker": body.ticker, "margin_usdt": m}


class TestnetScheduleIn(BaseModel):
    days: Optional[List[bool]] = None        # seven flags, Monday..Sunday (UTC day)
    skip_holidays: Optional[bool] = None


def _scan_schedule_view() -> dict:
    import market_hours
    return {"days": list(_cfg.SCAN_DAYS), "skip_holidays": bool(_cfg.SCAN_SKIP_HOLIDAYS),
            "blocked_now": market_hours.schedule_block_reason(_cfg.SCAN_DAYS, _cfg.SCAN_SKIP_HOLIDAYS)}


@app.post("/api/config/scan-schedule")
async def set_scan_schedule(body: TestnetScheduleIn):
    """Weekdays (UTC, Mon..Sun) on which the bot looks for NEW signals, and whether NYSE holidays are skipped.
    Off = no new signal opens and no shadow record is captured; open trades are still managed."""
    if body.days is not None:
        if len(body.days) != 7:
            raise HTTPException(422, "days must hold seven flags, Monday..Sunday")
        _cfg.SCAN_DAYS[:] = [bool(x) for x in body.days]
    if body.skip_holidays is not None:
        _cfg.SCAN_SKIP_HOLIDAYS = bool(body.skip_holidays)
    _cfg.save_scan_schedule()
    logger.info(f"[SCHEDULE] scan: days={_cfg.SCAN_DAYS} skip_holidays={_cfg.SCAN_SKIP_HOLIDAYS}")
    view = _scan_schedule_view()
    await broadcast_event({"type": "config_changed", "key": "scan_schedule", "value": view})
    return view


@app.post("/api/config/testnet-schedule")
async def set_testnet_schedule(body: TestnetScheduleIn):
    """Weekdays on which NEW testnet trades may open (Mon..Sun, UTC day of the signal) and whether NYSE holidays
    are skipped. Gates new trades only; open ones are still managed. A blocked signal is recorded as skipped."""
    if body.days is not None:
        if len(body.days) != 7:
            raise HTTPException(422, "days must hold seven flags, Monday..Sunday")
        _cfg.TESTNET_DAYS[:] = [bool(x) for x in body.days]
    if body.skip_holidays is not None:
        _cfg.TESTNET_SKIP_HOLIDAYS = bool(body.skip_holidays)
    _cfg.save_testnet_trading(_cfg.TESTNET_TRADING_ENABLED)
    logger.info(f"[TESTNET] schedule: days={_cfg.TESTNET_DAYS} skip_holidays={_cfg.TESTNET_SKIP_HOLIDAYS}")
    sched = testnet_trader.status()["schedule"]
    await broadcast_event({"type": "config_changed", "key": "testnet_schedule", "value": sched})
    return sched


@app.post("/api/testnet/test")
async def test_testnet():
    """Checks the testnet keys: endpoint, free balance, contract sizes and minimums. Places no order."""
    return await testnet_trader.test_connection()


class IntrabarCheckIn(BaseModel):
    enabled: bool


@app.post("/api/config/intrabar-check")
async def set_intrabar_check(body: IntrabarCheckIn):
    """Turns the 1m-candle TP1/TP2/SL check on or off live (no restart).
    ON catches wicks that touch a level between two live-ticker polls; OFF
    restores the old behavior (live ticker poll + closed-bar check only).
    See config.INTRABAR_CHECK_ENABLED."""
    if body.enabled == _cfg.INTRABAR_CHECK_ENABLED:
        return {"intrabar_check_enabled": _cfg.INTRABAR_CHECK_ENABLED, "changed": False}

    _cfg.INTRABAR_CHECK_ENABLED = body.enabled
    _cfg.save_intrabar_check(_cfg.INTRABAR_CHECK_ENABLED)
    await broadcast_event({"type": "config_changed", "key": "intrabar_check_enabled", "value": _cfg.INTRABAR_CHECK_ENABLED})
    return {"intrabar_check_enabled": _cfg.INTRABAR_CHECK_ENABLED, "changed": True}


class AiFilterIn(BaseModel):
    """Every field optional — only the ones sent are changed."""
    enabled: Optional[bool] = None
    model: Optional[str] = Field(None, min_length=3, max_length=80, pattern=r"^[A-Za-z0-9._-]+$")
    timeout_s: Optional[int] = Field(None, ge=5, le=120)
    grounding: Optional[bool] = None
    news: Optional[bool] = None


@app.post("/api/config/ai-filter")
async def set_ai_filter(body: AiFilterIn):
    """Live settings of the AI verdict (Gemini second opinion, informational only —
    see config.py AI VERDICT and ai_filter.py). No restart needed."""
    settings = _cfg.update_ai_filter(enabled=body.enabled, model=body.model,
                                     timeout_s=body.timeout_s, grounding=body.grounding, news=body.news)
    await broadcast_event({"type": "config_changed", "key": "ai_filter", "value": settings})
    return settings


@app.post("/api/ai/test")
async def ai_test():
    """One tiny real request to Gemini with the current settings: is the key set,
    is the model reachable, does the answer parse. Never raises — failures come back
    as {ok: false, status, message} (Discord twin: !ai test)."""
    return await ai_filter.test_connection()


@app.post("/api/ai/news-test")
async def ai_news_test():
    """Forces a re-read of every RSS news feed now (ignoring the cache) and reports each
    one: {ok, sources: [{name, ok, count, latency_s, status}]}. Never raises
    (Discord twin: !ai news test)."""
    return await news_feed.test_feeds()


@app.get("/api/ai/stats")
async def ai_stats(origin: str = "live"):
    """Win rate / PnL of closed trades grouped by the AI verdict and by news_risk —
    the check of whether the verdict predicts anything (Discord twin: !aistats)."""
    origin = _origin_param(origin)
    return {**ai_filter.compute_stats(origin=origin), "settings": _cfg.ai_filter_settings()}


class EntryBlockIn(BaseModel):
    key: str   # one of config.ENTRY_BLOCK_KEYS: a_long / a_short / u_long / u_short
    mode: str  # one of config.ENTRY_BLOCK_MODES: allow / block_trend / block_all
               # (with ticker + timeframe also "inherit": drop the override)
    ticker: Optional[str] = None     # set together with timeframe -> per pair/timeframe override
    timeframe: Optional[str] = None


@app.post("/api/config/entry-block")
async def set_entry_block(body: EntryBlockIn):
    """Switches one track+side off (in TREND only, or in every regime) or back
    on, live (no restart). Without ticker/timeframe it sets the global mode; with
    both it sets an override for that pair and timeframe ("inherit" removes it, so
    the global mode applies again). Open trades are NOT touched - this only stops
    new entries from opening. See config.ENTRY_BLOCK / ENTRY_BLOCK_OVERRIDES."""
    def _state(changed: bool):
        return {
            "entry_block": dict(_cfg.ENTRY_BLOCK),
            "entry_block_overrides": _cfg.entry_block_overrides_copy(),
            "changed": changed,
        }

    if body.key not in _cfg.ENTRY_BLOCK_KEYS:
        raise HTTPException(400, f"key must be one of {list(_cfg.ENTRY_BLOCK_KEYS)}")
    if (body.ticker is None) != (body.timeframe is None):
        raise HTTPException(400, "ticker and timeframe must be given together (or both omitted for the global switch)")

    if body.ticker is None:
        if body.mode not in _cfg.ENTRY_BLOCK_MODES:
            raise HTTPException(400, f"mode must be one of {list(_cfg.ENTRY_BLOCK_MODES)}")
        if body.mode == _cfg.ENTRY_BLOCK.get(body.key):
            return _state(False)
        _cfg.ENTRY_BLOCK[body.key] = body.mode  # in place: is_entry_blocked() reads the same dict
        _cfg.save_entry_block()
        await broadcast_event({"type": "config_changed", "key": "entry_block", "value": dict(_cfg.ENTRY_BLOCK)})
        return _state(True)

    ticker = body.ticker.upper()
    if ticker not in _cfg.TICKERS:
        raise HTTPException(400, f"ticker must be one of {list(_cfg.TICKERS)}")
    if body.timeframe not in _cfg.TIMEFRAMES:
        raise HTTPException(400, f"timeframe must be one of {list(_cfg.TIMEFRAMES)}")
    if body.mode != "inherit" and body.mode not in _cfg.ENTRY_BLOCK_MODES:
        raise HTTPException(400, f"mode must be one of {list(_cfg.ENTRY_BLOCK_MODES)} or inherit")
    try:
        changed = _cfg.set_entry_block_override(
            ticker, body.timeframe, body.key, None if body.mode == "inherit" else body.mode,
        )
    except ValueError as e:
        raise HTTPException(400, str(e))
    if changed:
        await broadcast_event({"type": "config_changed", "key": "entry_block", "value": dict(_cfg.ENTRY_BLOCK)})
    return _state(changed)


class HurstBiasCorrectionIn(BaseModel):
    enabled: bool


@app.post("/api/config/hurst-bias-correction")
async def set_hurst_bias_correction(body: HurstBiasCorrectionIn):
    """Turns the Anis-Lloyd small-sample correction of the Hurst estimate on or
    off live (no restart). OFF restores the legacy uncorrected estimate that
    older tuned windows / min deviation were calibrated on. Read at call time
    by indicators.calculate_hurst, so the next scan and chart request use it.
    See config.HURST_BIAS_CORRECTION."""
    if body.enabled == _cfg.HURST_BIAS_CORRECTION:
        return {"hurst_bias_correction": _cfg.HURST_BIAS_CORRECTION, "changed": False}

    _cfg.HURST_BIAS_CORRECTION = body.enabled
    _cfg.save_hurst_bias_correction(_cfg.HURST_BIAS_CORRECTION)
    await broadcast_event({"type": "config_changed", "key": "hurst_bias_correction", "value": _cfg.HURST_BIAS_CORRECTION})
    return {"hurst_bias_correction": _cfg.HURST_BIAS_CORRECTION, "changed": True}


class UthaIn(BaseModel):
    enabled: bool


@app.post("/api/config/utha")
async def set_utha(body: UthaIn):
    if body.enabled == _cfg.UT_HEIKIN_ASHI:
        return {"ut_heikin_ashi": _cfg.UT_HEIKIN_ASHI, "changed": False}
    _cfg.UT_HEIKIN_ASHI = body.enabled
    _cfg.save_ut_ha(_cfg.UT_HEIKIN_ASHI)
    return {"ut_heikin_ashi": _cfg.UT_HEIKIN_ASHI, "changed": True}


# 🆕 API/UI key ("frama"/"chop"/"atr"/"htf"/"fake_break"/"liq_sweep") -> the
# actual attribute name in config.py. Changed strictly via _cfg.X = ..., NOT
# via a local variable — otherwise signals.py and chart_data.py (which also
# specifically read _cfg.X/config.X) wouldn't see the runtime change and
# would keep running on the old value.
_FILTER_ATTR = {
    "frama": "ENABLE_FRAMA_FILTER",
    "slope": "ENABLE_SLOPE_FILTER",
    "chop": "ENABLE_CHOP_FILTER",
    "atr": "ENABLE_ATR_FILTER",
    "htf": "ENABLE_MTF_BIAS",
    "fake_break": "ENABLE_FAKE_BREAK_FILTER",
    "liq_sweep": "ENABLE_LIQ_SWEEP_FILTER",
    "hurst": "ENABLE_HURST_FILTER",
    "spread": "ENABLE_SPREAD_FILTER",
}


class FilterToggleIn(BaseModel):
    filter: str  # frama | slope | chop | atr | htf | fake_break | liq_sweep | hurst | spread
    enabled: bool


@app.post("/api/config/filters")
async def set_filter_toggle(body: FilterToggleIn):
    key = body.filter.lower()
    if key not in _FILTER_ATTR:
        raise HTTPException(400, f"filter must be one of {list(_FILTER_ATTR)}")

    attr = _FILTER_ATTR[key]
    if body.enabled == getattr(_cfg, attr):
        return {"filter_toggles": _current_filter_toggles(), "changed": False}

    setattr(_cfg, attr, body.enabled)
    save_filter_toggles(_current_filter_toggles())
    await broadcast_event({"type": "config_changed", "key": f"filter_{key}", "value": body.enabled})
    return {"filter_toggles": _current_filter_toggles(), "changed": True}


def _current_filter_toggles() -> dict:
    return {
        "frama": _cfg.ENABLE_FRAMA_FILTER,
        "slope": _cfg.ENABLE_SLOPE_FILTER,
        "chop": _cfg.ENABLE_CHOP_FILTER,
        "atr": _cfg.ENABLE_ATR_FILTER,
        "htf": _cfg.ENABLE_MTF_BIAS,
        "fake_break": _cfg.ENABLE_FAKE_BREAK_FILTER,
        "liq_sweep": _cfg.ENABLE_LIQ_SWEEP_FILTER,
        "hurst": _cfg.ENABLE_HURST_FILTER,
        "spread": _cfg.ENABLE_SPREAD_FILTER,
    }


class ChopIn(BaseModel):
    tf: str
    value: float


@app.post("/api/config/chop")
async def set_chop(body: ChopIn):
    tf = body.tf.lower()
    if tf not in TIMEFRAMES:
        raise HTTPException(400, f"tf must be one of {TIMEFRAMES}")
    if not (20.0 <= body.value <= 90.0):
        raise HTTPException(400, "value must be between 20 and 90")
    CHOP_THRESHOLD[tf] = body.value
    _cfg.save_chop(CHOP_THRESHOLD)
    return {"chop_threshold": CHOP_THRESHOLD}


class HurstWindowIn(BaseModel):
    tf: str
    value: int


@app.post("/api/config/hurst_window")
async def set_hurst_window(body: HurstWindowIn):
    tf = body.tf.lower()
    if tf not in TIMEFRAMES:
        raise HTTPException(400, f"tf must be one of {TIMEFRAMES}")
    # 🆕 FIX (2026-09 audit): floor raised 16 -> 18. Windows 16 and 17 both
    # resolve to max_k = window // 2 = 8 in indicators._hurst_rs /
    # _hurst_window_numba's log-spaced chunk sizing, which leaves exactly
    # ONE chunk size — with a single (k, R/S) point there's no slope to fit,
    # so the function returns the neutral fallback 0.5 on EVERY bar,
    # silently zeroing out 100% of signals if ENABLE_HURST_FILTER is on.
    # Verified against the actual chunk-sizing code for every window 8-40:
    # 18 is the first value that produces >=2 distinct chunk sizes
    # (max_k=9 -> [8, 9]). Deliberately NOT raised further to e.g. 32+ for
    # "statistical robustness" — the per-pair windows already tuned and
    # running live in production (21 on BTC 4h, 23 on ETH 4h) sit well under
    # that and are validated by real trading results, not just theory; a
    # higher floor would lock operators out of re-entering their own
    # already-working values.
    if not (18 <= body.value <= 300):
        raise HTTPException(400, "value must be between 18 and 300 (16-17 always degrade to a meaningless neutral 0.5 — only one usable chunk size at that window length)")
    _cfg.HURST_WINDOW[tf] = body.value
    _cfg.save_hurst_window(_cfg.HURST_WINDOW)
    # 🆕 FIX (2026-09 audit): was missing here while present on the sibling
    # set_hurst_config endpoint below — open dashboards never learned about
    # a window change until manually reloaded.
    await broadcast_event({"type": "config_changed", "key": "hurst_window"})
    return {"hurst_window": _cfg.HURST_WINDOW}


class HurstConfigIn(BaseModel):
    hurst_min_deviation: Optional[float] = None
    hurst_mode: Optional[str] = None


@app.post("/api/config/hurst_config")
async def set_hurst_config(body: HurstConfigIn):
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")
    if "hurst_min_deviation" in updates and not (0.0 <= updates["hurst_min_deviation"] <= 0.5):
        raise HTTPException(400, "hurst_min_deviation must be between 0.0 and 0.5")
    if "hurst_mode" in updates and updates["hurst_mode"] not in ("trending_only", "symmetric"):
        raise HTTPException(400, "hurst_mode must be 'trending_only' or 'symmetric'")

    if "hurst_min_deviation" in updates:
        _cfg.HURST_MIN_DEVIATION = updates["hurst_min_deviation"]
    if "hurst_mode" in updates:
        _cfg.HURST_MODE = updates["hurst_mode"]

    _cfg.save_hurst_config({
        "HURST_MIN_DEVIATION": _cfg.HURST_MIN_DEVIATION,
        "HURST_MODE": _cfg.HURST_MODE,
    })
    await broadcast_event({"type": "config_changed", "key": "hurst_config"})
    return {"hurst_min_deviation": _cfg.HURST_MIN_DEVIATION, "hurst_mode": _cfg.HURST_MODE}


class TradeParamsIn(BaseModel):
    target_risk_dep: Optional[float] = None  # risk per trade, % of deposit (drives leverage)
    max_hold_bars: Optional[int] = None      # time stop: force-close a trade after this many bars


@app.post("/api/config/trade-params")
async def set_trade_params(body: TradeParamsIn):
    """Risk per trade and max bars to hold a trade, live (no restart).
    Applies to NEW positions (leverage is fixed at entry); max_hold_bars also
    applies to trades that are already open — the next bar-count check uses
    the new limit. See config.TARGET_RISK_DEP / config.MAX_HOLD_BARS."""
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")

    if "target_risk_dep" in updates:
        lo, hi = _cfg.TARGET_RISK_DEP_BOUNDS
        v = updates["target_risk_dep"]
        if not (v == v and lo <= v <= hi):  # v == v rejects NaN
            raise HTTPException(400, f"target_risk_dep must be between {lo} and {hi}")
    if "max_hold_bars" in updates:
        lo, hi = _cfg.MAX_HOLD_BARS_BOUNDS
        if not (lo <= updates["max_hold_bars"] <= hi):
            raise HTTPException(400, f"max_hold_bars must be between {lo} and {hi}")

    changed = False
    if "target_risk_dep" in updates and updates["target_risk_dep"] != _cfg.TARGET_RISK_DEP:
        _cfg.TARGET_RISK_DEP = updates["target_risk_dep"]
        changed = True
    if "max_hold_bars" in updates and updates["max_hold_bars"] != _cfg.MAX_HOLD_BARS:
        _cfg.MAX_HOLD_BARS = updates["max_hold_bars"]
        changed = True

    if changed:
        _cfg.save_trade_params()
        await broadcast_event({"type": "config_changed", "key": "trade_params"})
    return {
        "target_risk_dep": _cfg.TARGET_RISK_DEP,
        "max_hold_bars": _cfg.MAX_HOLD_BARS,
        "changed": changed,
    }


class TpConfigIn(BaseModel):
    param: str  # mode | limit | percentile | safe
    value: str


@app.post("/api/config/tpconfig")
async def set_tpconfig(body: TpConfigIn):
    param = body.param.lower()
    if param == "mode":
        if body.value.lower() == "safe":
            _cfg.USE_SAFE_TP = True
        elif body.value.lower() in ("aggressive", "aggr"):
            _cfg.USE_SAFE_TP = False
        else:
            raise HTTPException(400, "value must be 'safe' or 'aggressive'")
        save_tp_config()
    elif param == "limit":
        try:
            new_limit = int(body.value)
        except ValueError:
            raise HTTPException(400, "value must be a number")
        if not (5 <= new_limit <= 200):
            raise HTTPException(400, "limit must be between 5 and 200")
        _cfg.SIGNAL_HISTORY_LIMIT = new_limit
        save_tp_config()
    elif param == "keep":
        # how many records are STORED per side (0 = automatic, 3 x limit) - see
        # config.history_keep(); it never changes the calibration window (limit)
        try:
            new_keep = int(body.value)
        except ValueError:
            raise HTTPException(400, "value must be a number")
        if not (0 <= new_keep <= 2000):
            raise HTTPException(400, "keep must be 0 (automatic) or up to 2000")
        _cfg.SIGNAL_HISTORY_KEEP = new_keep
        save_tp_config()
    elif param in ("percentile", "safe"):
        try:
            new_pct = float(body.value)
        except ValueError:
            raise HTTPException(400, "value must be a number")
        if not (10 <= new_pct <= 99):
            raise HTTPException(400, "percentile must be between 10 and 99")
        if param == "percentile":
            _cfg.TP_PERCENTILE = new_pct / 100
        else:
            _cfg.SAFE_TP_PERCENTILE = new_pct / 100
        save_tp_config()
    else:
        raise HTTPException(400, "param must be mode|limit|keep|percentile|safe")

    return {
        "use_safe_tp": _cfg.USE_SAFE_TP,
        "tp_percentile": _cfg.TP_PERCENTILE,
        "safe_tp_percentile": _cfg.SAFE_TP_PERCENTILE,
        "signal_history_limit": _cfg.SIGNAL_HISTORY_LIMIT,
        "signal_history_keep": _cfg.SIGNAL_HISTORY_KEEP,
        "signal_history_keep_effective": _cfg.history_keep(),
    }


# =====================================================================
# 📐  INDICATOR PARAMETERS (FRAMA / MFI / Andean / UT Bot)
# Change signal logic live — like mode/htf, they require a state reset so
# warmed_up/bars_since aren't computed against a mixed old/new window.
# =====================================================================
_INDICATOR_BOUNDS = {
    "frama_len": ("FRAMA_LEN", int, 5, 100),
    "frama_mult": ("FRAMA_MULT", float, 0.5, 5.0),
    "mfi_len": ("MFI_LEN", int, 2, 50),
    "mfi_training": ("MFI_TRAINING", int, 100, 3000),
    "and_len": ("AND_LEN", int, 5, 100),
    "and_sig_len": ("AND_SIG_LEN", int, 2, 50),
    "lookback": ("LOOKBACK", int, 1, 20),
    "ut_sensitivity": ("UT_SENSITIVITY", float, 0.1, 10.0),
    "ut_period": ("UT_PERIOD", int, 2, 50),
    "bb_period": ("BB_PERIOD", int, 5, 100),
    "bb_stddev": ("BB_STDDEV", float, 0.5, 5.0),
    "sr_pivot_window": ("SR_PIVOT_WINDOW", int, 3, 50),
    "sr_max_levels": ("SR_MAX_LEVELS", int, 1, 10),
}


class IndicatorsIn(BaseModel):
    # Any subset of fields — a partial PATCH. See _INDICATOR_BOUNDS for the keys.
    frama_len: Optional[int] = None
    frama_mult: Optional[float] = None
    mfi_len: Optional[int] = None
    mfi_training: Optional[int] = None
    and_len: Optional[int] = None
    and_sig_len: Optional[int] = None
    lookback: Optional[int] = None
    ut_sensitivity: Optional[float] = None
    ut_period: Optional[int] = None
    bb_period: Optional[int] = None
    bb_stddev: Optional[float] = None
    sr_pivot_window: Optional[int] = None
    sr_max_levels: Optional[int] = None


@app.post("/api/config/indicators")
async def set_indicators(body: IndicatorsIn):
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")

    # 🆕 FIX: validation and application used to happen in the same loop — if
    # a PATCH updated several fields and one further down the list failed
    # bounds validation, the earlier fields had already been applied to
    # _cfg via setattr() before the exception aborted the request. The
    # response was an error, but _cfg was left partially mutated (and never
    # persisted via save_indicators(), which only ran after the loop) —
    # a silent, inconsistent half-applied state until the next successful
    # call or a restart. Now every field is validated first; setattr() only
    # runs once everything has passed.
    casted = {}
    for key, value in updates.items():
        attr, caster, lo, hi = _INDICATOR_BOUNDS[key]
        if not (lo <= value <= hi):
            raise HTTPException(400, f"{key} must be between {lo} and {hi}")
        casted[attr] = caster(value)

    # 🆕 FIX (external review): FRAMA's fractal-dimension calc needs an even
    # length (splits into two equal halves) — reject an odd value explicitly
    # here rather than letting calculate_frama() silently round it up, so
    # the person setting it knows their input didn't take effect as typed.
    if "frama_len" in updates and casted["FRAMA_LEN"] % 2 != 0:
        raise HTTPException(400, "frama_len must be even (FRAMA splits its window into two equal halves)")

    if _any_active_trades():
        raise HTTPException(409, "Cannot change indicator parameters while a trade is open on any pair/timeframe/track. Wait for it to close first.")

    for attr, value in casted.items():
        setattr(_cfg, attr, value)

    _cfg.save_indicators({
        "FRAMA_LEN": _cfg.FRAMA_LEN,
        "FRAMA_MULT": _cfg.FRAMA_MULT,
        "MFI_LEN": _cfg.MFI_LEN,
        "MFI_TRAINING": _cfg.MFI_TRAINING,
        "AND_LEN": _cfg.AND_LEN,
        "AND_SIG_LEN": _cfg.AND_SIG_LEN,
        "LOOKBACK": _cfg.LOOKBACK,
        "UT_SENSITIVITY": _cfg.UT_SENSITIVITY,
        "UT_PERIOD": _cfg.UT_PERIOD,
        "BB_PERIOD": _cfg.BB_PERIOD,
        "BB_STDDEV": _cfg.BB_STDDEV,
        "SR_PIVOT_WINDOW": _cfg.SR_PIVOT_WINDOW,
        "SR_MAX_LEVELS": _cfg.SR_MAX_LEVELS,
    })
    await _reset_states_after_regime_change()
    await broadcast_event({"type": "config_changed", "key": "indicators"})
    return {
        "frama_len": _cfg.FRAMA_LEN,
        "frama_mult": _cfg.FRAMA_MULT,
        "mfi_len": _cfg.MFI_LEN,
        "mfi_training": _cfg.MFI_TRAINING,
        "and_len": _cfg.AND_LEN,
        "and_sig_len": _cfg.AND_SIG_LEN,
        "lookback": _cfg.LOOKBACK,
        "ut_sensitivity": _cfg.UT_SENSITIVITY,
        "ut_period": _cfg.UT_PERIOD,
        "bb_period": _cfg.BB_PERIOD,
        "bb_stddev": _cfg.BB_STDDEV,
        "sr_pivot_window": _cfg.SR_PIVOT_WINDOW,
        "sr_max_levels": _cfg.SR_MAX_LEVELS,
    }


class VolumeProfileIn(BaseModel):
    # Any subset of fields — a partial PATCH, same as IndicatorsIn.
    enabled: Optional[bool] = None
    bins: Optional[int] = None
    lookback: Optional[int] = None
    value_area_pct: Optional[float] = None
    show_histogram: Optional[bool] = None
    histogram_side: Optional[str] = None  # "left" | "right"


@app.post("/api/config/volume-profile")
async def set_volume_profile(body: VolumeProfileIn):
    """Volume Profile (POC / Value Area) settings. Purely a chart overlay —
    unlike indicator params, it doesn't affect signal generation, so no
    state reset is needed here."""
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")

    # Validate everything first, apply only once everything passes — same
    # reasoning as set_indicators()/set_colors() above.
    if "bins" in updates and not (10 <= updates["bins"] <= 200):
        raise HTTPException(400, "bins must be between 10 and 200")
    if "lookback" in updates and not (50 <= updates["lookback"] <= 2000):
        raise HTTPException(400, "lookback must be between 50 and 2000")
    if "value_area_pct" in updates and not (0.5 <= updates["value_area_pct"] <= 0.95):
        raise HTTPException(400, "value_area_pct must be between 0.5 and 0.95")
    if "histogram_side" in updates and updates["histogram_side"] not in _cfg.VP_HISTOGRAM_SIDES:
        raise HTTPException(400, "histogram_side must be 'left' or 'right'")

    if "enabled" in updates:
        _cfg.VP_ENABLED = updates["enabled"]
    if "bins" in updates:
        _cfg.VP_BINS = updates["bins"]
    if "lookback" in updates:
        _cfg.VP_LOOKBACK = updates["lookback"]
    if "value_area_pct" in updates:
        _cfg.VP_VALUE_AREA_PCT = updates["value_area_pct"]
    if "show_histogram" in updates:
        _cfg.VP_SHOW_HISTOGRAM = updates["show_histogram"]
    if "histogram_side" in updates:
        _cfg.VP_HISTOGRAM_SIDE = updates["histogram_side"]

    _cfg.save_vp_config({
        "enabled": _cfg.VP_ENABLED,
        "bins": _cfg.VP_BINS,
        "lookback": _cfg.VP_LOOKBACK,
        "value_area_pct": _cfg.VP_VALUE_AREA_PCT,
        "show_histogram": _cfg.VP_SHOW_HISTOGRAM,
        "histogram_side": _cfg.VP_HISTOGRAM_SIDE,
    })
    await broadcast_event({"type": "config_changed", "key": "volume_profile"})
    return {
        "enabled": _cfg.VP_ENABLED,
        "bins": _cfg.VP_BINS,
        "lookback": _cfg.VP_LOOKBACK,
        "value_area_pct": _cfg.VP_VALUE_AREA_PCT,
        "show_histogram": _cfg.VP_SHOW_HISTOGRAM,
        "histogram_side": _cfg.VP_HISTOGRAM_SIDE,
    }


class ZonesIn(BaseModel):
    # Any subset of fields — a partial PATCH, same as VolumeProfileIn.
    enabled: Optional[bool] = None
    atr_period: Optional[int] = None
    lookback: Optional[int] = None
    base_bars: Optional[int] = None
    impulse_bars: Optional[int] = None
    max_zones: Optional[int] = None
    max_base_atr: Optional[float] = None
    min_displacement_atr: Optional[float] = None
    min_volume_ratio: Optional[float] = None


@app.post("/api/config/zones")
async def set_zones(body: ZonesIn):
    """Demand/supply zone detector (market_structure.detect_demand_supply_zones())
    settings. Purely a chart overlay right now — zone_context is computed
    onto every MarketStructure snapshot but nothing in confidence scoring
    or TP-obstacle capping reads it yet — so like Volume Profile, no state
    reset is needed here; disabling also skips the detector's per-bar work
    on the live scan path, not just the chart render."""
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")

    # Validate everything first, apply only once everything passes — same
    # reasoning as set_indicators()/set_volume_profile() above.
    if "atr_period" in updates and not (5 <= updates["atr_period"] <= 50):
        raise HTTPException(400, "atr_period must be between 5 and 50")
    if "lookback" in updates and not (50 <= updates["lookback"] <= 2000):
        raise HTTPException(400, "lookback must be between 50 and 2000")
    if "base_bars" in updates and not (2 <= updates["base_bars"] <= 10):
        raise HTTPException(400, "base_bars must be between 2 and 10")
    if "impulse_bars" in updates and not (1 <= updates["impulse_bars"] <= 10):
        raise HTTPException(400, "impulse_bars must be between 1 and 10")
    if "max_zones" in updates and not (1 <= updates["max_zones"] <= 20):
        raise HTTPException(400, "max_zones must be between 1 and 20")
    if "max_base_atr" in updates and not (0.1 <= updates["max_base_atr"] <= 5.0):
        raise HTTPException(400, "max_base_atr must be between 0.1 and 5.0")
    if "min_displacement_atr" in updates and not (0.1 <= updates["min_displacement_atr"] <= 5.0):
        raise HTTPException(400, "min_displacement_atr must be between 0.1 and 5.0")
    if "min_volume_ratio" in updates and not (0.5 <= updates["min_volume_ratio"] <= 5.0):
        raise HTTPException(400, "min_volume_ratio must be between 0.5 and 5.0")

    if "enabled" in updates:
        _cfg.ZONE_ENABLED = updates["enabled"]
    if "atr_period" in updates:
        _cfg.ZONE_ATR_PERIOD = updates["atr_period"]
    if "lookback" in updates:
        _cfg.ZONE_LOOKBACK = updates["lookback"]
    if "base_bars" in updates:
        _cfg.ZONE_BASE_BARS = updates["base_bars"]
    if "impulse_bars" in updates:
        _cfg.ZONE_IMPULSE_BARS = updates["impulse_bars"]
    if "max_zones" in updates:
        _cfg.ZONE_MAX_ZONES = updates["max_zones"]
    if "max_base_atr" in updates:
        _cfg.ZONE_MAX_BASE_ATR = updates["max_base_atr"]
    if "min_displacement_atr" in updates:
        _cfg.ZONE_MIN_DISPLACEMENT_ATR = updates["min_displacement_atr"]
    if "min_volume_ratio" in updates:
        _cfg.ZONE_MIN_VOLUME_RATIO = updates["min_volume_ratio"]

    _cfg.save_zone_config({
        "enabled": _cfg.ZONE_ENABLED,
        "atr_period": _cfg.ZONE_ATR_PERIOD,
        "lookback": _cfg.ZONE_LOOKBACK,
        "base_bars": _cfg.ZONE_BASE_BARS,
        "impulse_bars": _cfg.ZONE_IMPULSE_BARS,
        "max_zones": _cfg.ZONE_MAX_ZONES,
        "max_base_atr": _cfg.ZONE_MAX_BASE_ATR,
        "min_displacement_atr": _cfg.ZONE_MIN_DISPLACEMENT_ATR,
        "min_volume_ratio": _cfg.ZONE_MIN_VOLUME_RATIO,
    })
    await broadcast_event({"type": "config_changed", "key": "zones"})
    return {
        "enabled": _cfg.ZONE_ENABLED,
        "atr_period": _cfg.ZONE_ATR_PERIOD,
        "lookback": _cfg.ZONE_LOOKBACK,
        "base_bars": _cfg.ZONE_BASE_BARS,
        "impulse_bars": _cfg.ZONE_IMPULSE_BARS,
        "max_zones": _cfg.ZONE_MAX_ZONES,
        "max_base_atr": _cfg.ZONE_MAX_BASE_ATR,
        "min_displacement_atr": _cfg.ZONE_MIN_DISPLACEMENT_ATR,
        "min_volume_ratio": _cfg.ZONE_MIN_VOLUME_RATIO,
    }


# =====================================================================
# 🧭  SMC OVERLAY — BOS/CHoCH lines and open FVGs on the charts, purely visual
# =====================================================================
def _smc_overlay_settings() -> dict:
    return {
        "enabled": _cfg.SMC_OVERLAY_ENABLED,
        "show_breaks": _cfg.SMC_OVERLAY_SHOW_BREAKS,
        "show_fvg": _cfg.SMC_OVERLAY_SHOW_FVG,
        "swing_n": _cfg.SMC_OVERLAY_SWING_N,
        "lookback": _cfg.SMC_OVERLAY_LOOKBACK,
        "max_breaks": _cfg.SMC_OVERLAY_MAX_BREAKS,
        "max_fvgs": _cfg.SMC_OVERLAY_MAX_FVGS,
    }


class SmcOverlayIn(BaseModel):
    enabled: Optional[bool] = None
    show_breaks: Optional[bool] = None
    show_fvg: Optional[bool] = None
    swing_n: Optional[int] = None
    lookback: Optional[int] = None
    max_breaks: Optional[int] = None
    max_fvgs: Optional[int] = None


@app.post("/api/config/smc-overlay")
async def set_smc_overlay(body: SmcOverlayIn):
    """Chart overlay of smc.structure_overlay(): BOS/CHoCH break lines and still-open
    fair value gaps on the web chart and the Discord !chart picture. VISUAL ONLY - the
    !smcsim study found no tradable edge, so nothing here affects entries, filters,
    TP/SL or confidence, and nothing needs a state reset: the next chart request
    simply uses the new values."""
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")

    # Validate everything first, apply only once everything passes
    if "swing_n" in updates and not (2 <= updates["swing_n"] <= 10):
        raise HTTPException(400, "swing_n must be between 2 and 10")
    if "lookback" in updates and not (50 <= updates["lookback"] <= 1000):
        raise HTTPException(400, "lookback must be between 50 and 1000")
    if "max_breaks" in updates and not (1 <= updates["max_breaks"] <= 20):
        raise HTTPException(400, "max_breaks must be between 1 and 20")
    if "max_fvgs" in updates and not (1 <= updates["max_fvgs"] <= 20):
        raise HTTPException(400, "max_fvgs must be between 1 and 20")

    if "enabled" in updates:
        _cfg.SMC_OVERLAY_ENABLED = updates["enabled"]
    if "show_breaks" in updates:
        _cfg.SMC_OVERLAY_SHOW_BREAKS = updates["show_breaks"]
    if "show_fvg" in updates:
        _cfg.SMC_OVERLAY_SHOW_FVG = updates["show_fvg"]
    if "swing_n" in updates:
        _cfg.SMC_OVERLAY_SWING_N = updates["swing_n"]
    if "lookback" in updates:
        _cfg.SMC_OVERLAY_LOOKBACK = updates["lookback"]
    if "max_breaks" in updates:
        _cfg.SMC_OVERLAY_MAX_BREAKS = updates["max_breaks"]
    if "max_fvgs" in updates:
        _cfg.SMC_OVERLAY_MAX_FVGS = updates["max_fvgs"]

    _cfg.save_smc_overlay_config(_smc_overlay_settings())
    await broadcast_event({"type": "config_changed", "key": "smc_overlay"})
    return _smc_overlay_settings()


def _nwe_settings() -> dict:
    return {
        "h": _cfg.NWE_H,
        "mult": _cfg.NWE_MULT,
        "window": _cfg.NWE_WINDOW,
        "style": _cfg.NWE_STYLE,
        "show_mid": _cfg.NWE_SHOW_MID,
    }


class NweIn(BaseModel):
    h: Optional[float] = None
    mult: Optional[float] = None
    window: Optional[int] = None
    style: Optional[str] = None
    show_mid: Optional[bool] = None


@app.post("/api/config/nwe")
async def set_nwe(body: NweIn):
    """Nadaraya-Watson Envelope on the web TA tab. VISUAL ONLY: nothing in the signal path reads it, so
    nothing needs a state reset - the TA tab refetches and uses the new values."""
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")

    # Validate everything first, apply only once everything passes
    for key, (lo, hi) in _cfg.NWE_LIMITS.items():
        if key in updates:
            v = updates[key]
            if not math.isfinite(v) or not (lo <= v <= hi):
                raise HTTPException(400, f"{key} must be between {lo} and {hi}")
    if "style" in updates and updates["style"] not in _cfg.NWE_STYLES:
        raise HTTPException(400, f"style must be one of {', '.join(_cfg.NWE_STYLES)}")

    if "h" in updates:
        _cfg.NWE_H = float(updates["h"])
    if "mult" in updates:
        _cfg.NWE_MULT = float(updates["mult"])
    if "window" in updates:
        _cfg.NWE_WINDOW = int(updates["window"])
    if "style" in updates:
        _cfg.NWE_STYLE = updates["style"]
    if "show_mid" in updates:
        _cfg.NWE_SHOW_MID = updates["show_mid"]

    _cfg.save_nwe_config(_nwe_settings())
    await broadcast_event({"type": "config_changed", "key": "nwe"})
    return _nwe_settings()


def _supertrend_settings() -> dict:
    return {"period": _cfg.SUPERTREND_PERIOD, "mult": _cfg.SUPERTREND_MULT}


class SupertrendIn(BaseModel):
    period: Optional[int] = None
    mult: Optional[float] = None


@app.post("/api/config/supertrend")
async def set_supertrend(body: SupertrendIn):
    """Supertrend on the web TA tab (and the top-bar HTF badge). VISUAL ONLY: nothing in the signal path
    reads it, so no state reset - the TA tab and the badge simply recalculate with the new values."""
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")
    for key, (lo, hi) in _cfg.SUPERTREND_LIMITS.items():
        if key in updates:
            v = updates[key]
            if not math.isfinite(v) or not (lo <= v <= hi):
                raise HTTPException(400, f"{key} must be between {lo} and {hi}")
    if "period" in updates:
        _cfg.SUPERTREND_PERIOD = int(updates["period"])
    if "mult" in updates:
        _cfg.SUPERTREND_MULT = float(updates["mult"])
    _cfg.save_supertrend_config(_supertrend_settings())
    clear_htf_cache()   # the badge's cached direction was calculated with the old parameters
    await broadcast_event({"type": "config_changed", "key": "supertrend"})
    return _supertrend_settings()


def _rsi_settings() -> dict:
    return {"period": _cfg.RSI_PERIOD, "overbought": _cfg.RSI_OVERBOUGHT, "oversold": _cfg.RSI_OVERSOLD}


class RsiIn(BaseModel):
    period: Optional[int] = None
    overbought: Optional[float] = None
    oversold: Optional[float] = None


@app.post("/api/config/rsi")
async def set_rsi(body: RsiIn):
    """RSI strip on the web TA tab. VISUAL ONLY: nothing in the signal path reads it, so no state reset -
    the TA tab simply recalculates with the new values."""
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")
    for key, (lo, hi) in _cfg.RSI_LIMITS.items():
        if key in updates:
            v = updates[key]
            if not math.isfinite(v) or not (lo <= v <= hi):
                raise HTTPException(400, f"{key} must be between {lo:g} and {hi:g}")
    # validated as a pair: the limits already keep overbought above 50 and oversold below it
    if "period" in updates:
        _cfg.RSI_PERIOD = int(updates["period"])
    if "overbought" in updates:
        _cfg.RSI_OVERBOUGHT = float(updates["overbought"])
    if "oversold" in updates:
        _cfg.RSI_OVERSOLD = float(updates["oversold"])
    _cfg.save_rsi_config(_rsi_settings())
    await broadcast_event({"type": "config_changed", "key": "rsi"})
    return _rsi_settings()


class ChartLineIn(BaseModel):
    id: str
    price: float
    color: Optional[str] = None   # #RRGGBB; empty = the default "Custom line" colour from Settings
    title: Optional[str] = None   # short label shown on the price axis
    width: Optional[int] = None   # 1..4 px (empty = 1)
    style: Optional[str] = None   # solid / dashed / dotted (empty = solid)


class ChartLinesIn(BaseModel):
    ticker: str
    lines: List[ChartLineIn]


_LINE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


@app.get("/api/chart-lines")
async def get_chart_lines(ticker: str):
    """The horizontal lines the user placed on this pair's chart (Chart tab)."""
    return {"lines": _cfg.CHART_LINES.get(ticker, [])}


@app.post("/api/chart-lines")
async def set_chart_lines(body: ChartLinesIn):
    """Replace the whole list of lines for one pair (add / move / delete all go through here).
    VISUAL ONLY: nothing in the signal path reads it. Other open dashboards get a `chart_lines` event."""
    if body.ticker not in _cfg.TICKERS:
        raise HTTPException(400, f"Unknown pair: {body.ticker}")
    if len(body.lines) > _cfg.CHART_LINES_MAX:
        raise HTTPException(400, f"At most {_cfg.CHART_LINES_MAX} lines per pair")
    seen = set()
    clean = []
    for l in body.lines:
        if not _LINE_ID_RE.match(l.id) or l.id in seen:
            raise HTTPException(400, "Invalid or duplicate line id")
        if not math.isfinite(l.price) or l.price <= 0:
            raise HTTPException(400, "price must be a positive number")
        seen.add(l.id)
        item = {"id": l.id, "price": float(l.price)}
        if l.color:
            if not _HEX_RE.match(l.color):
                raise HTTPException(400, "color must be in #RRGGBB format")
            item["color"] = l.color
        title = (l.title or "").strip()
        if len(title) > _cfg.CHART_LINE_TITLE_MAX:
            raise HTTPException(400, f"title is at most {_cfg.CHART_LINE_TITLE_MAX} characters")
        if title:
            item["title"] = title
        if l.width is not None:
            if l.width not in _cfg.CHART_LINE_WIDTHS:
                raise HTTPException(400, f"width must be one of {', '.join(map(str, _cfg.CHART_LINE_WIDTHS))}")
            item["width"] = l.width
        if l.style:
            if l.style not in _cfg.CHART_LINE_STYLES:
                raise HTTPException(400, f"style must be one of {', '.join(_cfg.CHART_LINE_STYLES)}")
            item["style"] = l.style
        clean.append(item)
    if clean:
        _cfg.CHART_LINES[body.ticker] = clean
    else:
        _cfg.CHART_LINES.pop(body.ticker, None)
    _cfg.save_chart_lines(_cfg.CHART_LINES)
    await broadcast_event({"type": "chart_lines", "ticker": body.ticker})
    return {"lines": clean}


# =====================================================================
# 🎨  CHART COLORS — purely visual, no need to reset state
# =====================================================================
_HEX_RE = re.compile(r"^#[0-9a-fA-F]{6}$")


class ColorsIn(BaseModel):
    frama: Optional[str] = None
    bb: Optional[str] = None
    support: Optional[str] = None
    resistance: Optional[str] = None
    poc: Optional[str] = None
    mfi_line: Optional[str] = None
    mfi_overbought: Optional[str] = None
    mfi_oversold: Optional[str] = None
    candle_up: Optional[str] = None
    candle_down: Optional[str] = None
    tp_line: Optional[str] = None
    sl_line: Optional[str] = None
    signal_long: Optional[str] = None
    signal_short: Optional[str] = None
    nwe_upper: Optional[str] = None
    nwe_lower: Optional[str] = None
    nwe_mid: Optional[str] = None
    supertrend_up: Optional[str] = None
    supertrend_down: Optional[str] = None
    rsi_line: Optional[str] = None
    user_line: Optional[str] = None


@app.post("/api/config/colors")
async def set_colors(body: ColorsIn):
    updates = body.model_dump(exclude_none=True)
    if not updates:
        raise HTTPException(400, "At least one field is required")

    # 🆕 FIX: same class of bug as set_indicators() above — validation and
    # application used to be a single loop, so a later invalid hex color in
    # a multi-field request left the earlier, already-validated colors
    # applied to the shared _cfg.CHART_COLORS dict in place, with the request
    # still failing overall and nothing saved to disk. Validate every color
    # first, apply only once everything passes.
    for key, value in updates.items():
        if not _HEX_RE.match(value):
            raise HTTPException(400, f"{key}: color must be in #RRGGBB format")
    for key, value in updates.items():
        _cfg.CHART_COLORS[key] = value

    _cfg.save_colors(_cfg.CHART_COLORS)
    await broadcast_event({"type": "config_changed", "key": "colors"})
    return _cfg.CHART_COLORS


# =====================================================================
# 🌐  FRONTEND STATIC ASSETS (built web/dist, see the root Dockerfile)
# Registered LAST: /api/*, /ws/*, /docs, etc. earlier in the file match
# first, and this mount catches everything else — index.html and assets.
# =====================================================================
import os
from fastapi.staticfiles import StaticFiles

_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
if os.path.isdir(_STATIC_DIR):
    app.mount("/", StaticFiles(directory=_STATIC_DIR, html=True), name="frontend")
else:
    logger.warning(f"[WEB] Static dir not found at {_STATIC_DIR} — the frontend won't be served "
                    f"(normal for a local run without building web/, see the README)")
