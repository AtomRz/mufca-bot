import os
import json
import copy
import math
import time
import threading
import logging
from typing import List, Optional, Tuple
from dotenv import load_dotenv

load_dotenv()

logger = logging.getLogger(__name__)

# =====================================================================
# ⚙️  BASIC SETTINGS
# =====================================================================
DISCORD_TOKEN = os.getenv("DISCORD_TOKEN", "")
# Discord is entirely optional: with no token, or DISCORD_ENABLED=false, the
# bot runs scanner + web dashboard only — no gateway connection is attempted,
# no channel messages, no !commands. See bot.py's ensure_engine_started() /
# main.py for how startup no longer depends on Discord's on_ready firing.
DISCORD_ENABLED = bool(DISCORD_TOKEN) and os.getenv("DISCORD_ENABLED", "true").strip().lower() != "false"

# 🆕 Basic Auth for the web UI. If neither is set, the dashboard stays open
# (for local development), but a loud warning is logged on startup.
WEB_USERNAME = os.getenv("WEB_USERNAME", "")
WEB_PASSWORD = os.getenv("WEB_PASSWORD", "")
CHANNEL_NAME = os.getenv("CHANNEL_NAME", "general")

# 🆕 Push notifications to Android via Firebase Cloud Messaging.
# The service account file is NOT committed to the repo (it's public!) — it's
# placed manually on the server, in the same persistent volume as
# signals_history.json.
FIREBASE_CREDENTIALS_PATH = os.getenv("FIREBASE_CREDENTIALS_PATH", "/app/data/firebase-credentials.json")

# 🆕 DATA_DIR can be overridden (local runs/tests); the Docker default is unchanged.
DATA_DIR = os.getenv("DATA_DIR", "/app/data")
os.makedirs(DATA_DIR, exist_ok=True)

# =====================================================================
# 🔑  EXTERNAL API KEYS
# =====================================================================
ETHERSCAN_API_KEY  = os.getenv("ETHERSCAN_API_KEY", "")
COINGECKO_API_KEY  = os.getenv("COINGECKO_API_KEY", "")   # Demo key (free)
GEMINI_API_KEY     = os.getenv("GEMINI_API_KEY", "")      # optional — AI second opinion (see AI VERDICT below)

# =====================================================================
# 📡  ON-CHAIN SETTINGS
# =====================================================================
ONCHAIN_FLOW_THRESHOLD_ETH    = 5_000   # ETH — threshold for a "normal" signal
ONCHAIN_FLOW_THRESHOLD_LARGE_ETH = 20_000  # ETH — threshold for a "large" signal
ONCHAIN_ENABLED               = bool(ETHERSCAN_API_KEY and COINGECKO_API_KEY)

# Exchange-wallet anomaly guard. The on-chain flow signal reads an ETH outflow
# from a tracked exchange wallet as accumulation (bullish). That assumption
# breaks when a hot wallet is drained (hack, emergency cold-storage move): the
# 2026-10-30 Binance incident emptied the tracked wallet (160k -> 305 ETH) and
# the bot read it as a "large outflow = bullish" signal while the market crashed.
# A balance change this large *relative to the wallet's own size* is treated as
# an anomaly, not as market flow: flow is forced neutral, leverage is reduced
# and an alert is raised.
ONCHAIN_ANOMALY_MIN_BALANCE_ETH = 5_000  # only judge wallets that held at least this much in the previous snapshot
ONCHAIN_ANOMALY_CHANGE_FRACTION = 0.50   # |balance change| / previous balance at or above this = anomaly
# Absolute floor on the wallet's own move. Binance hot wallets / hubs / custody
# addresses routinely swing 10k-20k ETH (withdrawal batches, sweeps), which is
# >=50% of a 14k wallet but nothing next to the 2026-10-30 drain (160k ETH).
# Moves below this are logged as "large but below floor" and not alerted.
ONCHAIN_ANOMALY_MIN_CHANGE_ETH  = 30_000
ONCHAIN_ANOMALY_HOLD_SECONDS    = 4 * 3600  # keep on-chain flow neutralized this long after an anomaly
ONCHAIN_ANOMALY_LEV_DELTA       = -1     # leverage adjustment while an anomaly is active (unknown risk -> less leverage)

# Market shock guard. Detects an abnormal price move (a multiple of the ATR
# measured *before* the move) over the last few closed bars - news-driven
# cascades (exchange hacks, flash crashes) that the trend/reversal tracks are
# not built for. By default it only warns (Discord alert + dashboard status);
# SHOCK_GUARD_BLOCK_ENTRIES = True also stops new entries while a shock is active.
SHOCK_GUARD_ENABLED                = True
SHOCK_GUARD_BARS                   = 4      # move is measured over this many closed bars
SHOCK_GUARD_ATR_MULT               = 5.0    # |close move| >= this x ATR(14) at the start of the window
# SHOCK_GUARD_BLOCK_ENTRIES (block new entries while a shock is active) is a
# runtime toggle persisted to disk - defined further down, next to the other
# web-editable toggles (it needs safe_json_load, which is defined later).
SHOCK_GUARD_ALERT_COOLDOWN_SECONDS = 3600   # at most one alert per ticker/timeframe per this window

# =====================================================================
# 🔒  THREAD-SAFE FILE OPERATIONS
# =====================================================================

_file_locks: dict = {}
_file_locks_lock = threading.Lock()

def get_file_lock(filename: str) -> threading.Lock:
    with _file_locks_lock:
        if filename not in _file_locks:
            _file_locks[filename] = threading.Lock()
        return _file_locks[filename]

def safe_json_load(filename: str, default: dict = None) -> dict:
    if default is None:
        default = {}
    lock = get_file_lock(filename)
    with lock:
        try:
            with open(filename, "r") as f:
                data = json.load(f)
        except FileNotFoundError:
            # normal scenario — first run, no file yet. deepcopy: callers pass
            # module-level defaults (and mutate what they get back — e.g. TICKERS
            # used to BE the DEFAULT_TICKERS list object), which must stay pristine.
            return copy.deepcopy(default)
        except Exception as e:
            # 🆕 FIX: previously ANY error (corrupted JSON, no read permission,
            # disk unavailable) was silently swallowed and returned default —
            # the same behavior as an honest "file doesn't exist yet". The
            # difference is that the former is a real data loss/unavailability
            # worth knowing about, not something to silently continue past
            # with an empty config.
            logger.error(f"[CONFIG] Failed to load {filename}, using default: {e}")
            return copy.deepcopy(default)
    # 🆕 FIX: valid JSON of the wrong shape (a list, null, a number — e.g. a
    # hand-edited file) used to be returned as-is, and every loader that then
    # did data.get(...) or {**defaults, **data} crashed at IMPORT time, so the
    # whole bot failed to start. A dict-shaped default means a dict is expected.
    if isinstance(default, dict) and not isinstance(data, dict):
        logger.error(f"[CONFIG] {filename} holds {type(data).__name__}, expected an object — using default")
        return copy.deepcopy(default)
    return data


def _coerce_like(key: str, value, default, source: str):
    """Coerces one hand-editable config value to the type of its default, or
    returns the default (and logs) when it can't — so a single bad key doesn't
    take the whole file, or the bot, down."""
    try:
        if isinstance(default, bool):
            if isinstance(value, bool):
                return value
            if isinstance(value, str) and value.strip().lower() in ("true", "false"):
                return value.strip().lower() == "true"
            raise ValueError("not a boolean")
        if isinstance(default, int):
            if isinstance(value, bool):
                raise ValueError("bool is not a number")
            if isinstance(value, float) and value.is_integer():
                return int(value)
            if isinstance(value, int):
                return value
            raise ValueError("not an integer")
        if isinstance(default, float):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise ValueError("not a finite number")
            return float(value)
        if isinstance(default, str):
            if isinstance(value, str):
                return value
            raise ValueError("not a string")
        return value
    except ValueError as e:
        logger.error(f"[CONFIG] {source}[{key!r}]={value!r} invalid ({e}) — using default {default!r}")
        return default


def _load_typed(filename: str, defaults: dict) -> dict:
    """Loads a flat settings file: every key comes from `defaults`, overridden
    by the file's value only if it has the right type."""
    data = safe_json_load(filename, defaults)
    return {k: (_coerce_like(k, data[k], d, os.path.basename(filename)) if k in data else d)
            for k, d in defaults.items()}

def safe_json_save(filename: str, data: dict):
    lock = get_file_lock(filename)
    with lock:
        try:
            temp_file = filename + ".tmp"
            with open(temp_file, "w") as f:
                json.dump(data, f, indent=2)
            os.replace(temp_file, filename)
        except Exception as e:
            logger.error(f"Failed to save {filename}: {e}")

# 🆕 Refresh interval for on-chain data (Etherscan/CoinGecko), configurable
# from the web UI following the same pattern as SCAN_INTERVAL_SECONDS — live
# changes without a container restart. Used to be hardcoded to 3600s in two
# places (onchain.py _cache_get + bot.py market_scanner), now there's a
# single source of truth.
# Lives here (not in the ON-CHAIN SETTINGS block above) because it depends on
# safe_json_load/safe_json_save, defined just above.
ONCHAIN_INTERVAL_OPTIONS = (900, 1800, 3600)  # 15m / 30m / 1h
ONCHAIN_INTERVAL_FILE = os.path.join(DATA_DIR, "onchain_interval.json")

def load_onchain_interval() -> int:
    data = safe_json_load(ONCHAIN_INTERVAL_FILE, {"seconds": 1800})
    seconds = data.get("seconds", 1800)
    return seconds if seconds in ONCHAIN_INTERVAL_OPTIONS else 1800

def save_onchain_interval(seconds: int):
    if seconds not in ONCHAIN_INTERVAL_OPTIONS:
        raise ValueError(f"onchain interval must be one of {ONCHAIN_INTERVAL_OPTIONS}, got {seconds}")
    safe_json_save(ONCHAIN_INTERVAL_FILE, {"seconds": seconds})

ONCHAIN_CACHE_TTL = load_onchain_interval()   # seconds — balance refresh interval (default 30m)

# =====================================================================
# 📉  DERIVATIVES (Funding Rate + Open Interest) — futures-only
# =====================================================================
# Only meaningful for perpetual futures (MARKET_MODE == "futures") — funding
# rate and open interest don't exist for spot trading. Persisted toggle
# (default ON, unlike the opt-in Hurst filter) — this only ever ADDS a bias
# adjustment on top of on-chain, the same class of signal Atom is already
# running, not a new gating mechanism that could block trades outright.
DERIVATIVES_FILE = os.path.join(DATA_DIR, "derivatives.json")

def load_derivatives_enabled() -> bool:
    return _load_typed(DERIVATIVES_FILE, {"enabled": True})["enabled"]

def save_derivatives_enabled(enabled: bool):
    safe_json_save(DERIVATIVES_FILE, {"enabled": bool(enabled)})

DERIVATIVES_ENABLED = load_derivatives_enabled()

DERIVATIVES_INTERVAL_OPTIONS = (900, 1800, 3600)  # 15m / 30m / 1h — same choices as on-chain
DERIVATIVES_INTERVAL_FILE = os.path.join(DATA_DIR, "derivatives_interval.json")

def load_derivatives_interval() -> int:
    data = safe_json_load(DERIVATIVES_INTERVAL_FILE, {"seconds": 900})
    seconds = data.get("seconds", 900)
    return seconds if seconds in DERIVATIVES_INTERVAL_OPTIONS else 900

def save_derivatives_interval(seconds: int):
    if seconds not in DERIVATIVES_INTERVAL_OPTIONS:
        raise ValueError(f"derivatives interval must be one of {DERIVATIVES_INTERVAL_OPTIONS}, got {seconds}")
    safe_json_save(DERIVATIVES_INTERVAL_FILE, {"seconds": seconds})

# 🆕 Shorter default than on-chain (15m vs 1h) — funding rate and OI move
# meaningfully within a single 1h/4h trading timeframe, unlike ETH exchange
# balances, which only shift enough to matter over longer windows.
DERIVATIVES_CACHE_TTL = load_derivatives_interval()

# Funding rate beyond this (as a fraction, e.g. 0.0005 = 0.05%) is read as
# "crowd is one-sided" — contrarian bias against that side. Typical Gate.io
# perpetual funding sits in a much narrower band most of the time; this
# threshold marks a genuine outlier, not routine funding noise.
FUNDING_RATE_EXTREME_THRESHOLD = 0.0005

# Open Interest change (as a fraction of the previous snapshot) beyond this,
# within one DERIVATIVES_CACHE_TTL window, is read as a meaningful shift in
# positioning (not just normal noise) — feeds into lev_delta the same way
# on-chain flow strength does.
OI_DELTA_THRESHOLD = 0.03

# =====================================================================
# 📊  PAIRS TO SCAN
# =====================================================================
DEFAULT_TICKERS = ["BTC/USDT", "ETH/USDT"]
PAIRS_FILE = os.path.join(DATA_DIR, "pairs.json")

def load_tickers() -> List[str]:
    """🆕 FIX: validate the stored list — non-strings/blank entries are dropped,
    names normalised to upper case, duplicates removed, and an unusable or
    empty result falls back to the defaults instead of leaving the bot with
    nothing (or a non-list) to scan."""
    data = safe_json_load(PAIRS_FILE, {"tickers": list(DEFAULT_TICKERS)})
    raw = data.get("tickers")
    out: List[str] = []
    if isinstance(raw, list):
        for t in raw:
            if isinstance(t, str) and t.strip():
                t = t.strip().upper()
                if t not in out:
                    out.append(t)
    if not out:
        logger.error(f"[CONFIG] pairs.json has no usable tickers ({raw!r}) — using defaults {DEFAULT_TICKERS}")
        return list(DEFAULT_TICKERS)
    return out

def save_tickers(tickers: List[str]):
    safe_json_save(PAIRS_FILE, {"tickers": tickers})

TICKERS: List[str] = load_tickers()

# =====================================================================
# ⏱️  TIMEFRAME SETTINGS
# =====================================================================
TIMEFRAMES = ["1h", "4h"]

# =====================================================================
# 🗄️  LOCAL CANDLE DATABASE (candles.py -> data/candles.db)
# =====================================================================
# Gate serves only the last 10 000 candles per timeframe (~7 days of 1m), so the bot
# keeps its own growing copy of every closed bar for the scanned pairs.
CANDLES_ENABLED = True
CANDLES_TIMEFRAMES = ("1m", "5m", "15m", "1h", "4h", "1d")
CANDLES_CYCLE_SECONDS = 600   # how often the collector tops up (a pass is 1 request per pair x timeframe)

# =====================================================================
# 🔧  FILTER TOGGLES (mirrors Pine Script input.bool)
# 🆕 These used to be plain True constants hardcoded in the code — they
# couldn't be turned off from the UI. Now, like HTF_BIAS/UT_HEIKIN_ASHI, they
# persist to JSON and are read via _cfg.ENABLE_X (NOT a bare import —
# otherwise, after a runtime change via /api/config/filters, the old imported
# copies in signals.py and chart_data.py would stay frozen at their original
# value).
# =====================================================================
FILTERS_FILE = os.path.join(DATA_DIR, "filter_toggles.json")

DEFAULT_FILTER_TOGGLES = {
    "frama": True,       # use_frama_filter
    "slope": True,       # 🆕 FRAMA slope confirmation (used to be always on, no switch)
    "chop": True,        # use_chop
    "atr": True,         # use_atr_f
    "htf": True,         # enable_mtf_bias
    "fake_break": True,  # 🆕 used to always apply unconditionally, no input.bool equivalent
    "liq_sweep": True,   # 🆕 used to always apply unconditionally, no input.bool equivalent
    "hurst": True,       # on by default (validated live; trending_only mode, see HURST section below)
    "spread": True,      # on by default — starts in warm-up/logging-only mode, see SPREAD section below
}

def load_filter_toggles() -> dict:
    # missing keys (a filter added after the file was written) and wrongly
    # typed values (e.g. "false" as a string — truthy!) fall back to defaults
    return _load_typed(FILTERS_FILE, DEFAULT_FILTER_TOGGLES)

def save_filter_toggles(toggles: dict):
    safe_json_save(FILTERS_FILE, toggles)

_filter_toggles = load_filter_toggles()
ENABLE_FRAMA_FILTER      = _filter_toggles["frama"]       # use_frama_filter
ENABLE_SLOPE_FILTER      = _filter_toggles["slope"]
ENABLE_CHOP_FILTER       = _filter_toggles["chop"]        # use_chop
ENABLE_ATR_FILTER        = _filter_toggles["atr"]         # use_atr_f
ENABLE_MTF_BIAS          = _filter_toggles["htf"]         # enable_mtf_bias
ENABLE_FAKE_BREAK_FILTER = _filter_toggles["fake_break"]
ENABLE_LIQ_SWEEP_FILTER  = _filter_toggles["liq_sweep"]
ENABLE_HURST_FILTER      = _filter_toggles["hurst"]
ENABLE_SPREAD_FILTER     = _filter_toggles["spread"]

# =====================================================================
# 🎛️  PER-PAIR / PER-TIMEFRAME FILTER OVERRIDES (auto-tuning)
# =====================================================================
# The global toggles above are the default. The auto-tuner (!autofilter /
# POST /api/autofilter) can pin a different set of backtestable filters for a
# single (ticker, timeframe); those live here and win over the global toggles.
# Layout: {"active": {"BTC/USDT": {"4h": {"frama": True, ...}}},
#          "previous": <the active map before the last apply, for revert>,
#          "applied_at": <unix ts>, "meta": {"BTC/USDT": {"4h": {...}}}}
# Only the 8 backtestable keys are stored (spread is live-only, always global).
FILTER_OVERRIDES_FILE = os.path.join(DATA_DIR, "filter_overrides.json")
BACKTEST_FILTER_KEYS = ("frama", "slope", "chop", "atr", "htf", "fake_break", "liq_sweep", "hurst")

_filter_overrides_lock = threading.RLock()

def _empty_overrides() -> dict:
    return {"active": {}, "previous": {}, "applied_at": 0, "meta": {}}

def _clean_override_map(raw) -> dict:
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for tk, tfs in raw.items():
        if not isinstance(tfs, dict):
            continue
        for tf, flags in tfs.items():
            if not isinstance(flags, dict):
                continue
            clean = {k: flags[k] for k in BACKTEST_FILTER_KEYS if isinstance(flags.get(k), bool)}
            if len(clean) == len(BACKTEST_FILTER_KEYS):
                out.setdefault(str(tk), {})[str(tf)] = clean
    return out

# Pinned set used when filter_overrides.json does not exist yet (the auto-tuner's validated result for ETH 4h).
_DEFAULT_OVERRIDES_ACTIVE = {
    "ETH/USDT": {"4h": {"frama": True, "slope": False, "chop": True, "atr": True,
                        "htf": True, "fake_break": True, "liq_sweep": False, "hurst": True}},
}

def _default_overrides() -> dict:
    return {"active": _DEFAULT_OVERRIDES_ACTIVE, "previous": {}, "applied_at": 0, "meta": {}}

def load_filter_overrides() -> dict:
    data = safe_json_load(FILTER_OVERRIDES_FILE, _default_overrides())
    if not isinstance(data, dict):
        data = {}
    meta = data.get("meta")
    applied = data.get("applied_at")
    return {
        "active": _clean_override_map(data.get("active")),
        "previous": _clean_override_map(data.get("previous")),
        "applied_at": applied if isinstance(applied, (int, float)) else 0,
        "meta": meta if isinstance(meta, dict) else {},
    }

_filter_overrides = load_filter_overrides()

def _save_filter_overrides():
    safe_json_save(FILTER_OVERRIDES_FILE, _filter_overrides)

def global_filter_flags() -> dict:
    """Backtestable filter flags from the global toggles (read at call time)."""
    g = globals()
    return {
        "frama": bool(g["ENABLE_FRAMA_FILTER"]),
        "slope": bool(g["ENABLE_SLOPE_FILTER"]),
        "chop": bool(g["ENABLE_CHOP_FILTER"]),
        "atr": bool(g["ENABLE_ATR_FILTER"]),
        "htf": bool(g["ENABLE_MTF_BIAS"]),
        "fake_break": bool(g["ENABLE_FAKE_BREAK_FILTER"]),
        "liq_sweep": bool(g["ENABLE_LIQ_SWEEP_FILTER"]),
        "hurst": bool(g["ENABLE_HURST_FILTER"]),
    }

def filter_flags_for(ticker: Optional[str], timeframe: Optional[str]) -> dict:
    """Effective flags for one (ticker, tf): the pinned override if any, else global."""
    if ticker is not None and timeframe is not None:
        with _filter_overrides_lock:
            ov = _filter_overrides["active"].get(ticker, {}).get(timeframe)
            if ov is not None:
                return dict(ov)
    return global_filter_flags()

def get_filter_overrides() -> dict:
    with _filter_overrides_lock:
        return copy.deepcopy(_filter_overrides)

def apply_filter_overrides(new_map: dict, meta: Optional[dict] = None):
    """Merges `new_map` into the active overrides (keeping the prior state for
    revert). Entries for other pairs/tfs are left untouched."""
    clean = _clean_override_map(new_map)
    with _filter_overrides_lock:
        _filter_overrides["previous"] = copy.deepcopy(_filter_overrides["active"])
        for tk, tfs in clean.items():
            for tf, flags in tfs.items():
                _filter_overrides["active"].setdefault(tk, {})[tf] = flags
                if meta and tk in meta and tf in meta[tk]:
                    _filter_overrides["meta"].setdefault(tk, {})[tf] = meta[tk][tf]
        _filter_overrides["applied_at"] = int(time.time())
        _save_filter_overrides()

def revert_filter_overrides() -> bool:
    with _filter_overrides_lock:
        if not _filter_overrides["previous"] and not _filter_overrides["active"]:
            return False
        _filter_overrides["active"], _filter_overrides["previous"] = (
            _filter_overrides["previous"], _filter_overrides["active"])
        _filter_overrides["applied_at"] = int(time.time())
        _save_filter_overrides()
        return True

def set_filter_override(ticker: str, timeframe: str, changes: Optional[dict]) -> dict:
    """Manually pins one (ticker, tf): `changes` ({filter: bool}) is applied on top of
    the flags in force right now. None drops the pin (back to the global toggles).
    Returns the effective flags afterwards. Keeps the prior state for revert."""
    with _filter_overrides_lock:
        _filter_overrides["previous"] = copy.deepcopy(_filter_overrides["active"])
        if changes is None:
            _filter_overrides["active"].get(ticker, {}).pop(timeframe, None)
            if not _filter_overrides["active"].get(ticker, True):
                _filter_overrides["active"].pop(ticker, None)
            _filter_overrides["meta"].get(ticker, {}).pop(timeframe, None)
        else:
            flags = filter_flags_for(ticker, timeframe)
            for k, v in changes.items():
                if k in BACKTEST_FILTER_KEYS:
                    flags[k] = bool(v)
            _filter_overrides["active"].setdefault(ticker, {})[timeframe] = flags
            # "at" = when THIS pin was made (unix seconds); the walk-forward audit anchors its
            # "since pin" window on it. Without it the audit fell back to the global applied_at,
            # which moves whenever any pair's pin changes.
            _filter_overrides["meta"].setdefault(ticker, {})[timeframe] = {"manual": True, "at": int(time.time())}
        _filter_overrides["applied_at"] = int(time.time())
        _save_filter_overrides()
        return filter_flags_for(ticker, timeframe)

def drop_ticker_filter_overrides(ticker: str) -> bool:
    """Housekeeping when a pair is removed from scanning: forgets every pin of that pair
    (active, the revert copy and the stats), so a later re-add starts from the global
    toggles instead of silently inheriting an old tuning, and no orphaned pin is left
    behind. Unlike set_filter_override() this does NOT make the change revertable -
    reverting must not bring pins back for a pair that is no longer tracked.
    Returns True when anything was removed."""
    with _filter_overrides_lock:
        found = False
        for key in ("active", "previous", "meta"):
            if _filter_overrides[key].pop(ticker, None) is not None:
                found = True
        if found:
            _filter_overrides["applied_at"] = int(time.time())
            _save_filter_overrides()
        return found

def clear_filter_overrides():
    """Drops every pinned set — all pairs/tfs fall back to the global toggles."""
    with _filter_overrides_lock:
        _filter_overrides["previous"] = copy.deepcopy(_filter_overrides["active"])
        _filter_overrides["active"] = {}
        _filter_overrides["meta"] = {}
        _filter_overrides["applied_at"] = int(time.time())
        _save_filter_overrides()

# Auto-tuner knobs (see signals.run_filter_autotune)
AUTOTUNE_FEE_PCT = 0.10           # assumed round-trip cost per trade, in % of price, deducted from every trade
AUTOTUNE_TRAIN_FRACTION = 0.6     # earliest share of trades used to pick the set; the rest validates it
AUTOTUNE_MIN_TRAIN_TRADES = 15    # a candidate set needs at least this many trades in the train window
AUTOTUNE_MIN_TEST_TRADES = 8      # ...and in the test window
AUTOTUNE_MIN_GAIN_SE = 1.0        # train total-PnL gain over the current set must exceed this many standard errors
AUTOTUNE_MIN_TEST_GAIN_SE = 0.5   # the test window must confirm the gain by at least this many standard errors

# Walk-forward check (see walk_forward.py) - read-only, changes no setting
WALKFWD_FOLDS = 4                    # test blocks after the initial training part (2-12)
WALKFWD_INITIAL_TRAIN_FRACTION = 0.4 # share of the usable bars that is only ever training data
WALKFWD_RECENT_FRACTION = 0.2        # newest share of the bars used for the pinned-set "recent" check
WALKFWD_MIN_SWITCHED_FOLDS = 2       # re-tuning must have switched the set in at least this many folds to be called "robust"

# Indicator optimizer (!indoptim / POST /api/indoptim) - reuses the AUTOTUNE_* fee,
# split and trade-count limits above; these three are its own.
INDOPT_TRIALS = 60                # parameter sets tried per pair/timeframe (the live set is always one of them)
INDOPT_BURN_IN_BARS = 100         # triggers before this bar are ignored for EVERY candidate (long-warm-up settings must not look worse)
INDOPT_PLATEAU_SHARE = 0.6        # share of the winner's one-step neighbours that must also beat the live set on the train window

# =====================================================================
# 📈  HURST EXPONENT (regime-clarity filter)
# =====================================================================
# A statistically distinct "second opinion" alongside CHOP — see
# indicators.calculate_hurst() for the full explanation. Direction-agnostic:
# rejects signals when the market is close to a random walk (neither
# trending nor mean-reverting in a statistically meaningful way), regardless
# of which side the signal is on. Not split per-track (A vs U) — that's a
# further refinement worth trying later once this baseline version has been
# validated live.
#
# 🆕 HURST_WINDOW is per-timeframe (like CHOP_THRESHOLD), not a single global
# constant — live comparison on ETHUSDT.P/BTCUSDT.P showed the optimal
# window differs meaningfully by pair AND timeframe (23 on ETH 4h, 21 on BTC
# 4h, 29 on ETH 1h). It does not scale linearly with the timeframe's bar
# duration the way a fixed multiplier would suggest — it's tied to how fast
# THIS instrument/TF's trends actually confirm, not calendar time. Defaults
# below are a reasonable starting point (from that testing), not a tuned
# value for every pair — adjust per pair/TF via the web Settings panel.
HURST_WINDOW_FILE = os.path.join(DATA_DIR, "hurst_window.json")
_HURST_WINDOW_DEFAULTS = {"1h": 261, "4h": 146}

def load_hurst_window() -> dict:
    """🆕 FIX (2026-09 audit, point 4): validate the loaded shape instead of
    trusting the file verbatim. A hand-edited or otherwise malformed
    hurst_window.json (e.g. a JSON list instead of an object, or a
    non-numeric value for one timeframe) used to pass straight through to
    HURST_WINDOW.get(tf, 100) and blow up with an AttributeError/TypeError
    on the very next scan. Falls back per-key rather than all-or-nothing, so
    one bad timeframe doesn't take the other one down with it."""
    data = safe_json_load(HURST_WINDOW_FILE, _HURST_WINDOW_DEFAULTS)
    if not isinstance(data, dict):
        logger.error(f"[CONFIG] hurst_window.json is not an object ({type(data).__name__}) — using defaults {_HURST_WINDOW_DEFAULTS}")
        return dict(_HURST_WINDOW_DEFAULTS)

    result = {}
    for tf in TIMEFRAMES:
        fallback = _HURST_WINDOW_DEFAULTS.get(tf, 100)
        v = data.get(tf, fallback)
        try:
            result[tf] = int(v)
        except (TypeError, ValueError):
            logger.error(f"[CONFIG] hurst_window.json[{tf!r}]={v!r} is not a valid int — using default {fallback}")
            result[tf] = fallback
            continue
        # 🆕 same bounds the web endpoint enforces (18..300): below 18 the
        # R/S estimator has a single chunk size and returns a constant 0.5 on
        # every bar, which silently blocks every signal once the filter is on.
        if not (18 <= result[tf] <= 300):
            logger.error(f"[CONFIG] hurst_window.json[{tf!r}]={v!r} outside 18..300 — using default {fallback}")
            result[tf] = fallback
    return result

def save_hurst_window(data: dict):
    safe_json_save(HURST_WINDOW_FILE, data)

HURST_WINDOW: dict = load_hurst_window()

# 🆕 R/S Hurst estimation is known to be biased upward on finite samples
# (a pure random walk tends to measure somewhat above the theoretical 0.5,
# not near it — confirmed empirically against synthetic random-walk data
# during testing). MIN_DEVIATION is set conservatively with that bias in
# mind, not as a naive "0.5 ± X".
#
# 🆕 HURST_MODE controls which side of 0.5 counts as "clear enough":
#   "trending_only" (default) — only H > 0.5 + deviation passes. A/U tracks
#     are trend-following/breakout entries (Andean+MFI crossover, UT Bot),
#     which lose more often in mean-reverting regimes (H < 0.5) than in
#     genuinely random ones — live comparison on ETHUSDT.P 4h showed
#     symmetric mode measurably dragging win rate down vs. no filter at all,
#     while trending_only measurably raised it.
#   "symmetric" — the original behavior, H > 0.5+dev OR H < 0.5-dev both
#     pass. Only appropriate if paired with a genuinely mean-reversion-style
#     entry, which neither A nor U track is.
HURST_FILE = os.path.join(DATA_DIR, "hurst_config.json")
_HURST_DEFAULTS = {
    "HURST_MIN_DEVIATION": 0.05,
    "HURST_MODE": "trending_only",   # "trending_only" | "symmetric"
}

def load_hurst_config() -> dict:
    """🆕 FIX (2026-09 audit, point 3): validate values pulled in from the
    file, not just merge them in blind. Previously a corrupted or
    hand-edited hurst_config.json with e.g. HURST_MODE="Trending" or null
    would merge straight over the default, and signals.py's
    `elif _cfg.HURST_MODE == "trending_only": ... else: (symmetric)` would
    silently fall through to symmetric mode — the opposite filter behavior
    from what trending_only was chosen for, with no error or log line
    anywhere. Same treatment for HURST_MIN_DEVIATION (must be a number in
    the range the /api/config/hurst_config endpoint itself enforces)."""
    data = safe_json_load(HURST_FILE, _HURST_DEFAULTS)
    if not isinstance(data, dict):
        logger.error(f"[CONFIG] hurst_config.json is not an object ({type(data).__name__}) — using defaults {_HURST_DEFAULTS}")
        return dict(_HURST_DEFAULTS)

    merged = {**_HURST_DEFAULTS, **data}

    if merged["HURST_MODE"] not in ("trending_only", "symmetric"):
        logger.error(f"[CONFIG] hurst_config.json HURST_MODE={merged['HURST_MODE']!r} invalid — using default {_HURST_DEFAULTS['HURST_MODE']!r}")
        merged["HURST_MODE"] = _HURST_DEFAULTS["HURST_MODE"]

    dev = merged["HURST_MIN_DEVIATION"]
    if not isinstance(dev, (int, float)) or isinstance(dev, bool) or not (0.0 <= dev <= 0.5):
        logger.error(f"[CONFIG] hurst_config.json HURST_MIN_DEVIATION={dev!r} invalid — using default {_HURST_DEFAULTS['HURST_MIN_DEVIATION']}")
        merged["HURST_MIN_DEVIATION"] = _HURST_DEFAULTS["HURST_MIN_DEVIATION"]

    return merged

def save_hurst_config(data: dict):
    safe_json_save(HURST_FILE, data)

_hurst_cfg = load_hurst_config()
HURST_MIN_DEVIATION = _hurst_cfg["HURST_MIN_DEVIATION"]
HURST_MODE = _hurst_cfg["HURST_MODE"]

# =====================================================================
# 📏  ORDER BOOK SPREAD (live liquidity gate) — futures & spot
# =====================================================================
# Order book depth isn't part of OHLCV, so unlike Hurst/CHOP/FRAMA this
# can't be backtested against history — the bot only ever sees the spread
# at the moment it fetches the book, not what it was on some past bar. That
# means this filter can only gate the LIVE scan path (bot.py -> check_signals'
# spread_info param), never backtest_history(): there, spread_info is always
# None and this gate is a structural no-op — not a bug, just the nature of
# the data.
#
# Two independent conditions, either one can trip the gate once enabled:
#   1) "eats too much of this signal's own SL risk" — needs no warm-up,
#      computable from the very first reading (spread_pct vs this signal's
#      sl_distance_pct).
#   2) "anomalously wide vs this pair's own recent history" — needs
#      SPREAD_MIN_SAMPLES_FOR_ANOMALY samples before it's meaningful; until
#      then it's simply skipped (treated as "not an anomaly"), not blocked
#      outright and not treated as a NaN-style failure. This is the
#      "warm-up" period Atom asked for: with the toggle OFF, bot.py still
#      fetches + records the order book every scan tick (see spread.py), so
#      by the time the toggle is flipped ON, the rolling-median baseline
#      per pair is already populated instead of starting cold.
#
# A flat percent-of-price threshold was deliberately NOT used (see chat
# discussion) — a major like BTC and a thin alt don't share a normal spread
# range, so a single absolute cutoff would be miscalibrated for one side of
# that split no matter where it's set. Both conditions below are relative
# instead: relative to this signal's own risk, and relative to this pair's
# own recent behavior.
SPREAD_HISTORY_FILE = os.path.join(DATA_DIR, "spread_history.json")
SPREAD_HISTORY_MAX_SAMPLES = 500          # rolling samples kept per ticker
SPREAD_MIN_SAMPLES_FOR_ANOMALY = 30       # below this, condition 2) is skipped (still warming up)
SPREAD_ANOMALY_MULT = 3.0                 # condition 2): current spread > this x rolling median
SPREAD_SL_EAT_MAX_PCT = 0.15              # condition 1): spread_pct > this x sl_distance_pct
SPREAD_HISTORY_SAVE_INTERVAL = 300        # seconds — throttled disk write, same pattern as OI baseline

# =====================================================================
# 🧮  ENTRY-FILTER FUNNEL COUNTERS (live)
# =====================================================================
# Per ticker/tf/track/side: how often a raw A/U trigger fired while the track was
# free, how many passed every enabled filter, and which filter rejected the rest
# (see filter_stats.py, shown by !filterstats). Counting only — never affects entries.
FILTER_STATS_FILE = os.path.join(DATA_DIR, "filter_stats.json")
FILTER_STATS_SAVE_INTERVAL = 300          # seconds — throttled disk write

# =====================================================================
# 🎯  SIGNAL TRACKS
# =====================================================================
# Single source of truth for the set of signal tracks. New code should
# iterate TRACKS / look up TRACK_LABELS instead of hardcoding track letters.
TRACKS = ("a", "u")
TRACK_LABELS = {"a": "A", "u": "U"}                  # single-letter, used in "A BUY", "U SELL", etc.
TRACK_NAMES = {"a": "Andean+MFI", "u": "UT Bot"}     # descriptive, used in "(Andean+MFI)", etc.
# 🆕 REMOVED (dead code cleanup): TRACK_FULL_NAMES = {"a": "Andean", ...}
# used to sit here, claimed by its own comment to be "used in Discord/web
# track selectors" — it wasn't; nothing in the codebase (backend or web
# frontend) ever read it. TRACK_LABELS and TRACK_NAMES above cover every
# actual display need.

# =====================================================================
# 📈  INDICATOR PARAMETERS
# =====================================================================
ATR_PERIOD = 14
ATR_MIN = 0.3
ATR_MAX = 4.5
CHOP_LENGTH = 14
CHOP_FILE = os.path.join(DATA_DIR, "chop_threshold.json")

_CHOP_DEFAULTS = {"1h": 55.0, "4h": 61.8}

def load_chop() -> dict:
    """🆕 FIX (parity with load_hurst_window): validate the loaded shape
    instead of trusting the file verbatim — chop_threshold.json had no such
    guard while hurst_window.json did, even though both are read the same
    way (a per-timeframe dict consumed via CHOP_THRESHOLD.get(tf, ...) at
    signal-check time). A hand-edited or corrupted file (a JSON list, or a
    non-numeric value for one timeframe) used to pass straight through and
    raise (float < str) the next time chop_v was compared against it. Falls
    back per-key, same as load_hurst_window, so one bad timeframe doesn't
    take the others down with it."""
    data = safe_json_load(CHOP_FILE, dict(_CHOP_DEFAULTS))
    if not isinstance(data, dict):
        logger.error(f"[CONFIG] chop_threshold.json is not an object ({type(data).__name__}) — using defaults {_CHOP_DEFAULTS}")
        return dict(_CHOP_DEFAULTS)

    result = {}
    for tf in TIMEFRAMES:
        fallback = _CHOP_DEFAULTS.get(tf, 61.8)
        v = data.get(tf, fallback)
        try:
            result[tf] = float(v)
        except (TypeError, ValueError):
            logger.error(f"[CONFIG] chop_threshold.json[{tf!r}]={v!r} is not a valid number — using default {fallback}")
            result[tf] = fallback
    return result

def save_chop(data: dict):
    safe_json_save(CHOP_FILE, data)

CHOP_THRESHOLD: dict = load_chop()

INDICATOR_FILE = os.path.join(DATA_DIR, "indicator_config.json")
_INDICATOR_DEFAULTS = {
    "FRAMA_LEN": 18,
    "FRAMA_MULT": 1.9,
    "MFI_LEN": 8,
    "MFI_TRAINING": 800,
    "AND_LEN": 23,
    "AND_SIG_LEN": 6,
    "LOOKBACK": 3,
    "UT_SENSITIVITY": 1.0,
    "UT_PERIOD": 10,
    "BB_PERIOD": 20,
    "BB_STDDEV": 2.0,
    "SR_PIVOT_WINDOW": 40,
    "SR_MAX_LEVELS": 4,
}

def load_indicators() -> dict:
    # missing keys / wrongly typed values fall back to defaults per key
    return _load_typed(INDICATOR_FILE, _INDICATOR_DEFAULTS)

def save_indicators(data: dict):
    safe_json_save(INDICATOR_FILE, data)

_indicators = load_indicators()
FRAMA_LEN = _indicators["FRAMA_LEN"]
FRAMA_MULT = _indicators["FRAMA_MULT"]
MFI_LEN = _indicators["MFI_LEN"]
MFI_TRAINING = _indicators["MFI_TRAINING"]
AND_LEN = _indicators["AND_LEN"]
AND_SIG_LEN = _indicators["AND_SIG_LEN"]
LOOKBACK = _indicators["LOOKBACK"]
UT_SENSITIVITY = _indicators["UT_SENSITIVITY"]
UT_PERIOD = _indicators["UT_PERIOD"]
BB_PERIOD = _indicators["BB_PERIOD"]
BB_STDDEV = _indicators["BB_STDDEV"]
SR_PIVOT_WINDOW = _indicators["SR_PIVOT_WINDOW"]
SR_MAX_LEVELS = _indicators["SR_MAX_LEVELS"]

# 🆕 TP obstacle-cap (external review, TP-obstacle stage): a support/
# resistance level needs at least this many raw pivot touches (see
# market_structure._cluster_levels' touch-count) to be considered
# significant enough to cap an adaptive TP2 target against — a level
# formed from a single stray pivot shouldn't be able to systematically
# clip profit. POC/VAH/VAL from the Volume Profile are always treated as
# significant regardless of this setting (they're already the single most
# important price/volume levels on the chart, not clustered pivots).
TP_CAP_MIN_TOUCHES = 2
# 🆕 Minimum history depth for finding S/R pivots in get_chart_data() —
# independent of the UI's selected barsLimit (100/200/300/500 bars). Levels
# formed deeper than the visible window still need to be included in the
# candidate sample, otherwise they're physically unreachable at a small
# barsLimit.
SR_MIN_LOOKBACK = 900

# 🆕 Web "TA" tab (trendlines.py): daily trend lines + forming pattern. VISUAL / INFORMATIONAL
# ONLY - nothing in the signal path reads it. Plain constants (not a persisted JSON config):
# the defaults live in trendlines.DEFAULTS; add a line here to override one,
# e.g. TA_MIN_TOUCHES = 2 for looser lines. Keys: pivot_n, lookback, min_touches, touch_atr,
# wick_atr, outer_atr, break_atr, break_recent, min_span, max_pivots, max_stale, max_dist_atr, top_lines,
# min_gap_atr, min_pattern_bars, min_alternations, flat_atr, flat_width, converge_ratio,
# diverge_ratio, flag_max_bars, pole_bars, pole_atr, project_bars, atr_period (TA_ + upper case).

# 🆕 (external review, S/R-zones polish): demand/supply zone detector
# (market_structure.detect_demand_supply_zones()) — previously only lived
# as getattr(_cfg, "ZONE_...", default) fallbacks in market_structure.py
# and chart.py, with no real home in config and no way to disable them or
# tune them from the web/Discord settings UI. Now a persisted JSON
# config, same pattern as VP_* just above — "enabled" plus the 8 numeric
# knobs, editable at runtime via /api/config/zones, applied immediately
# (no restart, no state reset — same reasoning as Volume Profile: this is
# a chart overlay, it doesn't affect signal generation).
ZONE_FILE = os.path.join(DATA_DIR, "zones.json")
_ZONE_DEFAULTS = {
    "enabled": True,
    "atr_period": 14,             # ATR period used for base-tightness and displacement-strength checks
    "lookback": 300,              # how many confirmed bars back to search for zones
    "base_bars": 4,               # consolidation ("base") window before a displacement move
    "impulse_bars": 3,            # bars after the base checked for a displacement move
    "max_zones": 5,               # kept per side (demand/supply) after merging/scoring
    "max_base_atr": 1.6,          # base must be tighter than this many ATRs to count as a "base"
    "min_displacement_atr": 1.1,  # minimum displacement (in ATRs) out of the base to count as an impulse
    "min_volume_ratio": 1.15,     # displacement bars' avg volume vs. the rolling mean, minimum to count
}

def load_zone_config() -> dict:
    return _load_typed(ZONE_FILE, _ZONE_DEFAULTS)

def save_zone_config(data: dict):
    safe_json_save(ZONE_FILE, data)

_zone_config = load_zone_config()
ZONE_ENABLED = _zone_config["enabled"]
ZONE_ATR_PERIOD = _zone_config["atr_period"]
ZONE_LOOKBACK = _zone_config["lookback"]
ZONE_BASE_BARS = _zone_config["base_bars"]
ZONE_IMPULSE_BARS = _zone_config["impulse_bars"]
ZONE_MAX_ZONES = _zone_config["max_zones"]
ZONE_MAX_BASE_ATR = _zone_config["max_base_atr"]
ZONE_MIN_DISPLACEMENT_ATR = _zone_config["min_displacement_atr"]
ZONE_MIN_VOLUME_RATIO = _zone_config["min_volume_ratio"]

# 🆕 Market-structure overlay (smc.structure_overlay()): BOS/CHoCH break lines and
# still-open fair value gaps on the web chart and the Discord !chart picture.
# VISUAL ONLY - the !smcsim event study found no tradable edge in these events, so
# nothing here feeds entries, filters, TP/SL or confidence. Off by default; same
# persisted-JSON pattern as the zones above, editable at runtime via
# /api/config/smc-overlay, applied on the next chart request (no restart, no state reset).
SMC_OVERLAY_FILE = os.path.join(DATA_DIR, "smc_overlay.json")
_SMC_OVERLAY_DEFAULTS = {
    "enabled": True,
    "show_breaks": True,    # BOS / CHoCH lines
    "show_fvg": True,       # still-open fair value gaps
    "swing_n": 5,           # bars on each side that confirm a swing high/low (bigger = fewer, more significant breaks)
    "lookback": 300,        # closed bars the structure is calculated over
    "max_breaks": 6,        # most recent break lines kept
    "max_fvgs": 6,          # most recent open gaps kept
}

def load_smc_overlay_config() -> dict:
    return _load_typed(SMC_OVERLAY_FILE, _SMC_OVERLAY_DEFAULTS)

def save_smc_overlay_config(data: dict):
    safe_json_save(SMC_OVERLAY_FILE, data)

_smc_overlay_config = load_smc_overlay_config()
SMC_OVERLAY_ENABLED = _smc_overlay_config["enabled"]
SMC_OVERLAY_SHOW_BREAKS = _smc_overlay_config["show_breaks"]
SMC_OVERLAY_SHOW_FVG = _smc_overlay_config["show_fvg"]
SMC_OVERLAY_SWING_N = _smc_overlay_config["swing_n"]
SMC_OVERLAY_LOOKBACK = _smc_overlay_config["lookback"]
SMC_OVERLAY_MAX_BREAKS = _smc_overlay_config["max_breaks"]
SMC_OVERLAY_MAX_FVGS = _smc_overlay_config["max_fvgs"]

# 🆕 Nadaraya-Watson Envelope on the web TA tab (trendlines.nw_envelope()): the kernel bandwidth,
# band multiplier and window, plus how the band lines are drawn. The three line colours live with the
# other chart colours (nwe_upper / nwe_lower / nwe_mid in chart_colors.json). VISUAL ONLY - nothing in the
# signal path reads it. Same persisted-JSON pattern as the overlays above, editable at runtime via
# /api/config/nwe; the TA tab simply refetches (no restart, no state reset).
NWE_FILE = os.path.join(DATA_DIR, "nwe.json")
NWE_STYLES = ("dashed", "dotted", "solid")
NWE_LIMITS = {"h": (1.0, 50.0), "mult": (0.5, 10.0), "window": (100, 600)}
_NWE_DEFAULTS = {
    "h": 8.0,            # Gaussian kernel bandwidth, in bars (bigger = smoother, slower)
    "mult": 3.0,         # band half-width = mult x mean absolute error
    "window": 500,       # closed daily bars the regression / error are calculated over
    "style": "dashed",   # how the upper / lower band lines are drawn
    "show_mid": True,    # the regression (middle) line
}

def load_nwe_config() -> dict:
    out = _load_typed(NWE_FILE, _NWE_DEFAULTS)
    for k, (lo, hi) in NWE_LIMITS.items():     # hand-edited file: out-of-range value -> default
        if not (lo <= out[k] <= hi):
            logger.error(f"[CONFIG] nwe.json[{k!r}]={out[k]!r} outside {lo}..{hi} - using default")
            out[k] = _NWE_DEFAULTS[k]
    if out["style"] not in NWE_STYLES:
        logger.error(f"[CONFIG] nwe.json['style']={out['style']!r} is not one of {NWE_STYLES} - using default")
        out["style"] = _NWE_DEFAULTS["style"]
    return out

def save_nwe_config(data: dict):
    safe_json_save(NWE_FILE, data)

_nwe_config = load_nwe_config()
NWE_H = _nwe_config["h"]
NWE_MULT = _nwe_config["mult"]
NWE_WINDOW = _nwe_config["window"]
NWE_STYLE = _nwe_config["style"]
NWE_SHOW_MID = _nwe_config["show_mid"]

# 🆕 Supertrend on the web TA tab (indicators.calculate_supertrend()): ATR period and multiplier. The two line colours live
# with the other chart colours (supertrend_up / supertrend_down in chart_colors.json). VISUAL ONLY -
# no filter or signal reads it. Editable at runtime via /api/config/supertrend (no restart, no state reset).
SUPERTREND_FILE = os.path.join(DATA_DIR, "supertrend.json")
SUPERTREND_LIMITS = {"period": (2, 100), "mult": (0.5, 10.0)}
_SUPERTREND_DEFAULTS = {
    "period": 10,        # ATR length, in bars
    "mult": 3.0,         # band distance = mult x ATR
}

def load_supertrend_config() -> dict:
    out = _load_typed(SUPERTREND_FILE, _SUPERTREND_DEFAULTS)
    for k, (lo, hi) in SUPERTREND_LIMITS.items():     # hand-edited file: out-of-range value -> default
        if not (lo <= out[k] <= hi):
            logger.error(f"[CONFIG] supertrend.json[{k!r}]={out[k]!r} outside {lo}..{hi} - using default")
            out[k] = _SUPERTREND_DEFAULTS[k]
    return out

def save_supertrend_config(data: dict):
    safe_json_save(SUPERTREND_FILE, data)

_supertrend_config = load_supertrend_config()
SUPERTREND_PERIOD = _supertrend_config["period"]
SUPERTREND_MULT = _supertrend_config["mult"]

# 🆕 RSI strip on the web TA tab (trendlines.rsi_json(): Wilder RSI of the closed bars): period and the two levels
# that shade the overbought / oversold zones. The line colour lives with the other chart colours (rsi_line in
# chart_colors.json). VISUAL ONLY - no filter or signal reads it. Editable at runtime via /api/config/rsi.
RSI_FILE = os.path.join(DATA_DIR, "rsi.json")
RSI_LIMITS = {"period": (2, 100), "overbought": (51.0, 99.0), "oversold": (1.0, 49.0)}
_RSI_DEFAULTS = {
    "period": 14,           # Wilder length, in bars
    "overbought": 70.0,     # the RSI above this level is overbought
    "oversold": 30.0,       # ... below this one oversold
}

def load_rsi_config() -> dict:
    out = _load_typed(RSI_FILE, _RSI_DEFAULTS)
    for k, (lo, hi) in RSI_LIMITS.items():            # hand-edited file: out-of-range value -> default
        if not (lo <= out[k] <= hi):
            logger.error(f"[CONFIG] rsi.json[{k!r}]={out[k]!r} outside {lo}..{hi} - using default")
            out[k] = _RSI_DEFAULTS[k]
    return out

def save_rsi_config(data: dict):
    safe_json_save(RSI_FILE, data)

_rsi_config = load_rsi_config()
RSI_PERIOD = _rsi_config["period"]
RSI_OVERBOUGHT = _rsi_config["overbought"]
RSI_OVERSOLD = _rsi_config["oversold"]

# =====================================================================
# 📊  VOLUME PROFILE (POC / Value Area)
# =====================================================================
# Approximated from OHLCV — see chart.calc_volume_profile() for why this is
# a TPO-style approximation rather than a tick-level "real" volume profile.
VP_FILE = os.path.join(DATA_DIR, "volume_profile.json")
_VP_DEFAULTS = {
    "enabled": True,
    "bins": 100,               # price buckets across the lookback window's range
    "lookback": 200,          # bars used to build the profile (independent of chart display limit)
    "value_area_pct": 0.70,   # fraction of volume that defines the Value Area around POC
    "show_histogram": True,   # False = keep the POC line + Value Area band, drop the histogram bars
    "histogram_side": "left",  # which edge of the chart the histogram bars grow from: "left" | "right"
}

VP_HISTOGRAM_SIDES = ("left", "right")

def load_vp_config() -> dict:
    return _load_typed(VP_FILE, _VP_DEFAULTS)

def save_vp_config(data: dict):
    safe_json_save(VP_FILE, data)

_vp_config = load_vp_config()
VP_ENABLED = _vp_config["enabled"]
VP_BINS = _vp_config["bins"]
VP_LOOKBACK = _vp_config["lookback"]
VP_VALUE_AREA_PCT = _vp_config["value_area_pct"]
VP_SHOW_HISTOGRAM = _vp_config["show_histogram"]
# any other string in the file (hand edit) falls back to the old behaviour
VP_HISTOGRAM_SIDE = _vp_config["histogram_side"] if _vp_config["histogram_side"] in VP_HISTOGRAM_SIDES else "right"

COOLDOWN_BARS = 2
# Bars a track stays blocked after a trade that closed at its ORIGINAL stop (exit
# label "sl" - not "sl_after_tp1", which banked half the position). Defaults to
# COOLDOWN_BARS, so nothing changes until it is raised. Why it exists: raw signal
# history showed re-entries within 5 bars of an SL exit doing worse than other
# re-entries (20 trades, small sample). A one-off replay of the CURRENT filter sets with
# different values (BTC/ETH 1h+4h, 9990 bars, fee 0.10%) found no value from 3 to 10 that
# beat the default beyond noise (pooled best +9.7 net on 459 trades, |z| < 1 per pair).
# Leave it at COOLDOWN_BARS unless a fresh measurement says otherwise.
COOLDOWN_AFTER_SL_BARS = COOLDOWN_BARS


def cooldown_bars_after(exit_type: str) -> int:
    """Cooldown (in bars of the trading timeframe) that follows a trade closed
    with this exit label. Only a full stop-out ("sl") uses COOLDOWN_AFTER_SL_BARS."""
    return COOLDOWN_AFTER_SL_BARS if exit_type == "sl" else COOLDOWN_BARS


MAX_ALLOWED_LEV = 10
TARGET_RISK_DEP = 5.0
# 🆕 Minimum R:R to open a trade (used to be a local MIN_RR=1.5 inside
# check_signals() — moved into config since it's now also used in
# get_market_pulse() for the topbar R:R indicator; single source of truth.
MIN_RR = 1.5

# 🆕 (external review): TP1/TP2 fallback R:R multipliers, used only when
# calculate_adaptive_tp() doesn't have enough closed history yet (< 3
# signals) to compute a real statistical TP1. TP2_FALLBACK_RR must stay
# strictly greater than TP1_FALLBACK_RR — calculate_combined_tp() used to
# apply a 1.5R "floor" to TP2 in this situation, assuming TP1 was a real
# (possibly too-close) statistical estimate; but the TP1 fallback itself
# is already 2.0R, wider than that floor, so the floor never actually
# bound and TP1 == TP2 on every signal for a ticker/tf/side/track with
# under 3 closed trades — collapsing the two-stage 50%/50% TP into a
# single target. TP2_FALLBACK_RR is used directly (not as a floor) in
# that case instead, so the two stay meaningfully distinct.
TP1_FALLBACK_RR = 2.0
TP2_FALLBACK_RR = 3.0

# 🆕 A single OHLC bar can't tell you whether price touched SL or TP first
# intrabar — only that both happened to be crossed somewhere within that
# bar's high/low range. This was always resolved by checking SL first (see
# check_tp_sl_hit in signals.py and the equivalent block in
# backtest_history()), in both live and backtest, but that ordering was
# implicit rather than a named, intentional choice. Made explicit here per
# an external code review's suggestion — "sl_first" is the conservative
# choice (assumes the worse outcome on ambiguous bars, rather than crediting
# a TP that may not have actually printed before the SL did). Changing this
# would need updating both of those call sites; it isn't currently read as
# a live branch, it's documentation of the policy already in effect.
SAME_BAR_EXIT_POLICY = "sl_first"  # the only implemented option currently

# 🆕 FIX (2026-09, real trade + Kimi audit): the SAME_BAR_EXIT_POLICY above
# only ever answered "SL vs TP2, which won" — it said nothing about TP1,
# because check_tp_sl_hit() never looked at TP1 at all on the closed-bar
# path. That made TP1 credit exist ONLY via bot.py's live ticker poll (once
# per scan cycle) — a bar that pierced TP1 and then reversed back through
# the ORIGINAL SL before the poll ever sampled the touch closed as a flat
# "sl" (full loss), even though TP1 demonstrably printed first on that
# bar's own OHLC. Real example that surfaced this: BTCUSDT.P 1h short,
# TP1=76,121.70, SL=77,570.81, bar O 77,001.5 / H 77,983.1 / L 75,921.0 /
# C 77,892.4 — L is below TP1, H is above SL, both crossed in one bar;
# closed as "sl" @ -0.96% instead of "sl_after_tp1" @ ~+0.47% modelled.
# SAME_BAR_TP1_POLICY governs ONLY the case where a single closed bar's
# low/high crosses BOTH TP1 and the (pre-TP1) SL — same category of
# unprovable intrabar ordering as SAME_BAR_EXIT_POLICY above, just for a
# different pair of levels:
#   "tp1_first" — (default) credit TP1 (move SL per TP1_SL_MODE, label the
#                 eventual exit "sl_after_tp1", blended PnL) whenever a bar
#                 crosses both — the resolution that actually fixes the bug
#                 above instead of just documenting it. TP1 sits much closer
#                 to entry than SL does (it's the earlier, smaller-move
#                 target by construction), so a bar that reaches both is far
#                 more often "ran a little, hit TP1, then reversed hard into
#                 SL" than the other way around — optimistic, but the more
#                 realistic default of the two.
#   "sl_first"  — assume the worse outcome on every ambiguous bar instead
#                 (the old, silent default — this is what let the bug above
#                 through). Available if a stretch of live sl_after_tp1
#                 trades under tp1_first looks too generous vs. what
#                 actually printed on the exchange and you want the
#                 conservative resolution back.
# Whichever is chosen, check_tp_sl_hit() (signals.py) and backtest_history()
# apply it identically so live and backtest keep agreeing on the same bars —
# for the SAME_BAR_TP1_POLICY question specifically (a bar hitting BOTH TP1
# and SL). They still DISAGREE on one narrower, deliberate case though (Kimi
# audit, pass 2): a bar that touches ONLY TP1 with no SL/TP2 in the same
# bar. backtest_history() credits tp1_reached straight from that bar's own
# OHLC (it has no other source of truth to consult). The live closed-bar
# path (check_tp_sl_hit) does NOT — it leaves tp1_hit False and waits for
# bot.py's live ticker poll to independently confirm the touch, on the
# reasoning that a signal bot never actually told the person to close 50%
# manually until that poll fires, so crediting it purely from a historical
# bar would model a partial close that was never actionable in real time.
# Net effect: backtest_history() is a little more optimistic than live on
# this one narrow case — a real trade can print "sl" where the backtest
# would have called "sl_after_tp1" for the identical bar. Worth remembering
# when comparing live hit-rate against backtest hit-rate for calibration;
# it is NOT the same gap the bug above was about (that one is fixed).
SAME_BAR_TP1_POLICY = "tp1_first"

# =====================================================================
# 🎯  SL-MOVE MODE AFTER TP1
# =====================================================================
# "breakeven"          — SL = entry (zero risk on the remainder, but more
#                         often catches a final shakeout retrace before
#                         continuing to TP2, especially in a choppy market)
# "quarter_tp1"        — SL = entry + (TP1 - entry) / 4
# "half_tp1"           — SL = entry + (TP1 - entry) / 2 (tighter than
#                         breakeven — already in profit; triggers more
#                         often on noise, but every trigger locks in a
#                         small guaranteed profit instead of zero)
# "three_quarter_tp1"  — SL = entry + (TP1 - entry) * 3/4
#
# 🆕 (external review, TP1-mode comparison): generalized from a 2-value
# enum (breakeven/half_tp1) to a fraction of the entry->TP1 distance, so
# quarter_tp1/three_quarter_tp1 exist as real, executable modes rather
# than needing their own bespoke code path. TP1_SL_MODE_FRACTIONS is a
# strict superset of the old two values — existing tp1_sl_mode.json files
# ("breakeven" or "half_tp1") keep working unchanged, no migration needed.
# _tp1_moved_sl() (signals.py) reads TP1_SL_FRACTION directly instead of
# special-casing mode strings, so live, backtest, and the tp1_sl_fraction
# override used by tp1_mode_comparison.py all share one formula.
TP1_SL_MODE_FRACTIONS = {
    "breakeven": 0.0,
    "quarter_tp1": 0.25,
    "half_tp1": 0.5,
    "three_quarter_tp1": 0.75,
}
TP1_SL_MODE_FILE = os.path.join(DATA_DIR, "tp1_sl_mode.json")

def load_tp1_sl_mode() -> str:
    data = safe_json_load(TP1_SL_MODE_FILE, {"tp1_sl_mode": "half_tp1"})
    mode = data.get("tp1_sl_mode", "half_tp1")
    return mode if mode in TP1_SL_MODE_FRACTIONS else "half_tp1"

def save_tp1_sl_mode(mode: str):
    if mode not in TP1_SL_MODE_FRACTIONS:
        raise ValueError(f"Unknown TP1_SL_MODE: {mode!r} (expected one of {list(TP1_SL_MODE_FRACTIONS)})")
    safe_json_save(TP1_SL_MODE_FILE, {"tp1_sl_mode": mode})

TP1_SL_MODE = load_tp1_sl_mode()
TP1_SL_FRACTION = TP1_SL_MODE_FRACTIONS[TP1_SL_MODE]

TP1_SL_MODE_LABELS = {
    "breakeven": "breakeven",
    "quarter_tp1": "1/4 of the way to TP1",
    "half_tp1": "halfway to TP1",
    "three_quarter_tp1": "3/4 of the way to TP1",
}

def tp1_sl_label(mode: str) -> str:
    """Human-readable description of a TP1_SL_MODE value — single source
    of truth for the notification text bot.py builds after a TP1 hit, so
    a new mode only needs a label added here, not in every notification
    call site."""
    return TP1_SL_MODE_LABELS.get(mode, mode)

# =====================================================================
# 🕯️  INTRABAR (1m CANDLE) TP1 / TP2 / SL CHECK
# =====================================================================
# 🆕 FIX (2026-10, real trade: SOL/USDT 4h short): TP1 used to be credited
# ONLY from bot.py's live ticker poll — one fetch_ticker()["last"] per scan
# cycle. A wick that pierced TP1 and pulled back between two polls was never
# seen (exchange low 106.27 vs TP1 106.47 on SOL while the poll only ever
# sampled prices above it), and the closed-bar fallback in check_tp_sl_hit()
# deliberately ignores a TP1-only touch, so SL never moved to the
# TP1_SL_MODE level even though the exchange printed TP1.
#
# ON  (default) — every scan, for each open trade, bot.py also fetches the 1m
#                 candles since the last check and replays their high/low in
#                 order against SL / TP1 / TP2. A wick can no longer slip
#                 between two polls, and SL-vs-TP1 ordering is resolved at 1m
#                 resolution instead of the whole timeframe bar. Costs one
#                 extra fetch_ohlcv per open trade per scan.
# OFF           — exactly the old behavior (live ticker poll + closed bar).
INTRABAR_CHECK_FILE = os.path.join(DATA_DIR, "intrabar_check.json")

def load_intrabar_check() -> bool:
    return _load_typed(INTRABAR_CHECK_FILE, {"enabled": True})["enabled"]

def save_intrabar_check(enabled: bool):
    safe_json_save(INTRABAR_CHECK_FILE, {"enabled": bool(enabled)})

INTRABAR_CHECK_ENABLED = load_intrabar_check()

# =====================================================================
# 🧪  TESTNET AUTO-TRADING (Gate.io demo trading only)
# =====================================================================
# When ON, testnet_trader.py mirrors every A-/U-track trade the bot opens on the Gate.io
# TESTNET (api-testnet.gateapi.io, demo money): market entry, exchange-side stop, 50% at TP1,
# the rest at TP2, stop moved after TP1. The leverage is the one the signal recommends.
# It never touches the real exchange: the client is built in sandbox mode and refuses to run
# if the futures URL is not a testnet one. Keys come from the container environment
# (GATE_TESTNET_KEY / GATE_TESTNET_SECRET), never from a file.
#   enabled - the header switch; OFF = no NEW testnet trades (open ones keep being managed)
#   pairs   - margin per trade for EACH tracked pair (the position size is margin x leverage);
#             0 = this pair is not traded. There is no common margin.
#   days    - seven flags, Monday..Sunday (UTC day of the signal): a NEW trade opens only on a ticked day.
#   skip_holidays - ON = no NEW trade on a NYSE holiday (New York date; weekends are not holidays).
#   Both only gate NEW trades: open ones keep being managed. A signal on a blocked day is recorded as skipped.
TESTNET_TRADING_FILE = os.path.join(DATA_DIR, "testnet_trading.json")
TESTNET_MARGIN_MIN = 1.0
TESTNET_MARGIN_MAX = 100000.0

def load_testnet_trading() -> dict:
    return _load_typed(TESTNET_TRADING_FILE, {"enabled": False, "pairs": {}, "margin_usdt": None,
                                                    "days": [True] * 7, "skip_holidays": False})

TESTNET_WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")


def _clean_testnet_days(raw) -> list:
    """Seven booleans Monday..Sunday; anything malformed means 'every day' (the old behaviour)."""
    if isinstance(raw, (list, tuple)) and len(raw) == 7:
        return [bool(x) for x in raw]
    return [True] * 7

# ── SIGNAL SCAN SCHEDULE ─────────────────────────────────────────────
# Same idea as the testnet schedule, but for the bot itself: on an unticked UTC weekday (or, with
# skip_holidays, on a NYSE holiday) NO new signal is opened and no shadow record is captured. Open trades keep
# being managed (SL / TP / intrabar checks). Default = every day, holidays traded (the old behaviour).
SCAN_SCHEDULE_FILE = os.path.join(DATA_DIR, "scan_schedule.json")

def load_scan_schedule() -> dict:
    return _load_typed(SCAN_SCHEDULE_FILE, {"days": [True] * 7, "skip_holidays": False})

_scan_cfg = load_scan_schedule()
SCAN_DAYS = _clean_testnet_days(_scan_cfg.get("days"))
SCAN_SKIP_HOLIDAYS = bool(_scan_cfg.get("skip_holidays", False))

def save_scan_schedule():
    safe_json_save(SCAN_SCHEDULE_FILE, {"days": list(SCAN_DAYS), "skip_holidays": bool(SCAN_SKIP_HOLIDAYS)})

def save_testnet_trading(enabled: bool, pairs: Optional[dict] = None):
    safe_json_save(TESTNET_TRADING_FILE, {
        "enabled": bool(enabled), "pairs": dict(TESTNET_PAIRS if pairs is None else pairs),
        "days": list(TESTNET_DAYS), "skip_holidays": bool(TESTNET_SKIP_HOLIDAYS),
    })

def _clean_testnet_pairs(raw) -> dict:
    out = {}
    for tk, v in (raw.items() if isinstance(raw, dict) else []):
        try:
            m = float(v)
        except (TypeError, ValueError):
            continue
        out[str(tk)] = 0.0 if m < TESTNET_MARGIN_MIN else min(m, TESTNET_MARGIN_MAX)
    return out

_testnet_cfg = load_testnet_trading()
TESTNET_TRADING_ENABLED = bool(_testnet_cfg.get("enabled", False))
TESTNET_PAIRS = _clean_testnet_pairs(_testnet_cfg.get("pairs"))
TESTNET_DAYS = _clean_testnet_days(_testnet_cfg.get("days"))
TESTNET_SKIP_HOLIDAYS = bool(_testnet_cfg.get("skip_holidays", False))
if _testnet_cfg.get("margin_usdt") is not None:        # older file with ONE common margin: every pair starts with it, then it is dropped
    _legacy = _clean_testnet_pairs({"x": _testnet_cfg["margin_usdt"]}).get("x", 0.0)
    for _t in TICKERS:
        TESTNET_PAIRS.setdefault(_t, _legacy)

def testnet_pair_margin(ticker: str) -> float:
    """Margin per trade for this pair; 0 = not traded (the header switch is applied by the caller)."""
    return float(TESTNET_PAIRS.get(ticker, 0.0))

# =====================================================================
# 🤖  AI VERDICT (Gemini second opinion — INFORMATIONAL ONLY)
# =====================================================================
# After a signal has been opened and its notifications are out, a background
# task sends a compact market snapshot + the signal's own levels to Gemini and
# stores the answer on the history record (record["ai"]): verdict
# approve / neutral / reject, confidence, news_risk, a short reason. It is shown
# next to the signal (Discord embed, web History tab) and aggregated by !aistats
# / the web AI tab so the verdict can be checked against real trade results.
# NOTHING gates entry on it — a missing key, a timeout or an API error just
# leaves the signal without a verdict ("no data").
#
# enabled    — master switch (no effect without GEMINI_API_KEY in the environment)
# model      — Gemini model code; see ai.google.dev/gemini-api/docs/models
# timeout_s  — hard limit for the whole request (grounded requests are slower)
# grounding  — let Gemini use Google Search for news/events (the news_risk field).
#              Billed per search query by Google (see their pricing page).
# news       — the bot collects headlines itself from free public RSS feeds (news_feed.py,
#              no keys) and puts them in the prompt as text. Cached, with a short timeout;
#              when the feeds are down the verdict is still requested, without news
#              (news_risk then comes back "unknown"). Independent of `grounding`.
AI_FILTER_FILE = os.path.join(DATA_DIR, "ai_filter.json")
AI_FILTER_DEFAULTS = {"enabled": True, "model": "gemini-3.5-flash-lite", "timeout_s": 60, "grounding": False, "news": True}
AI_TIMEOUT_OPTIONS = (10, 15, 25, 40, 60)

def load_ai_filter() -> dict:
    cfg = _load_typed(AI_FILTER_FILE, AI_FILTER_DEFAULTS)
    cfg["model"] = cfg["model"].strip() or AI_FILTER_DEFAULTS["model"]
    cfg["timeout_s"] = max(5, min(120, int(cfg["timeout_s"])))
    return cfg

def save_ai_filter(cfg: dict):
    safe_json_save(AI_FILTER_FILE, {
        "enabled": bool(cfg["enabled"]),
        "model": str(cfg["model"]).strip() or AI_FILTER_DEFAULTS["model"],
        "timeout_s": int(cfg["timeout_s"]),
        "grounding": bool(cfg["grounding"]),
        "news": bool(cfg["news"]),
    })

_ai_cfg = load_ai_filter()
AI_FILTER_ENABLED = _ai_cfg["enabled"]
AI_MODEL = _ai_cfg["model"]
AI_TIMEOUT_S = _ai_cfg["timeout_s"]
AI_GROUNDING = _ai_cfg["grounding"]
AI_NEWS = _ai_cfg["news"]

def ai_filter_settings() -> dict:
    """Current AI verdict settings as one dict (what the web API returns)."""
    return {
        "enabled": AI_FILTER_ENABLED, "model": AI_MODEL, "timeout_s": AI_TIMEOUT_S,
        "grounding": AI_GROUNDING, "news": AI_NEWS, "has_key": bool(GEMINI_API_KEY),
    }

def update_ai_filter(enabled=None, model=None, timeout_s=None, grounding=None, news=None) -> dict:
    """Changes the AI verdict settings live (None = leave as is), persists them and
    returns the new settings. Shared by the web endpoint and the !ai command."""
    global AI_FILTER_ENABLED, AI_MODEL, AI_TIMEOUT_S, AI_GROUNDING, AI_NEWS
    if enabled is not None:
        AI_FILTER_ENABLED = bool(enabled)
    if model is not None and str(model).strip():
        AI_MODEL = str(model).strip()
    if timeout_s is not None:
        AI_TIMEOUT_S = max(5, min(120, int(timeout_s)))
    if grounding is not None:
        AI_GROUNDING = bool(grounding)
    if news is not None:
        AI_NEWS = bool(news)
    save_ai_filter({"enabled": AI_FILTER_ENABLED, "model": AI_MODEL,
                    "timeout_s": AI_TIMEOUT_S, "grounding": AI_GROUNDING, "news": AI_NEWS})
    return ai_filter_settings()

# =====================================================================
# relative_strength / volume_profile in the displayed confidence score
# =====================================================================
# The Components study (!components, !structcheck) found no PnL effect that holds up
# (shorts: none; longs: only in one stretch of history), so the +-5 they add to the
# displayed score is noise. False = the score ignores both, but calc_confidence() still
# builds them and every record still stores them in confidence_components, so the
# forward check (!structcheck on later trades) keeps working. Set True to restore the
# old score.
COMPONENTS_IN_SCORE = False

# =====================================================================
# 🚫  PER-TRACK / PER-SIDE ENTRY SWITCHES
# =====================================================================
# Component backtest (ETH+BTC, 8000 bars) showed some track/side/regime
# combinations losing consistently (e.g. U-track long in TREND: win_rate
# 9-19% on n=31-47). relative_strength / volume_profile are informational
# confidence components and gate nothing, so there was no way to switch a
# weak combination off — this is that switch.
#
# One mode per track+side:
#   "allow"        — default, no change in behavior
#   "block_trend"  — don't open this track+side while regime == "TREND"
#   "block_all"    — don't open this track+side in any regime
#
# Applied in check_signals() right where the sig_{track}_{side} flags are
# finalized, so a blocked signal opens nothing: no in_long/in_short flag and
# no cooldown. (A-track only records the per-bar attempt mark, purely so the
# skip is logged once per bar instead of on every scan cycle.)
# Live scanning only: backtest_history() does NOT apply it, so !compsim /
# !tp1sim still show the unfiltered picture of each combination.
ENTRY_BLOCK_KEYS = ("a_long", "a_short", "u_long", "u_short")
ENTRY_BLOCK_MODES = ("allow", "block_trend", "block_all")
ENTRY_BLOCK_FILE = os.path.join(DATA_DIR, "entry_block.json")

# 🆕 Per pair + timeframe overrides on top of the global switches above.
#   ENTRY_BLOCK_OVERRIDES = {"ETH/USDT": {"4h": {"u_long": "allow"}}}
# An override holds an explicit mode for one track+side on one (pair, timeframe)
# and wins over the global mode there ("allow" re-enables an entry that the
# global switch turned off). No override = the global mode applies, so an
# existing entry_block.json (flat {key: mode}) keeps behaving exactly as before.
# Why: the per-pair/timeframe !compsim split showed U-track long in TREND is weak
# on 1h for both pairs but behaves differently on 4h, so one global switch
# could not express it.
ENTRY_BLOCK_OVERRIDES_KEY = "overrides"
_entry_block_lock = threading.Lock()

def _clean_entry_block_overrides(raw) -> dict:
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for ticker, tfs in raw.items():
        if not isinstance(ticker, str) or not isinstance(tfs, dict):
            continue
        for tf, modes in tfs.items():
            if not isinstance(tf, str) or not isinstance(modes, dict):
                continue
            for k, m in modes.items():
                if k in ENTRY_BLOCK_KEYS and m in ENTRY_BLOCK_MODES:
                    out.setdefault(ticker, {}).setdefault(tf, {})[k] = m
    return out

# Defaults when entry_block.json does not exist yet: U-track long is off in TREND, except on the
# (pair, timeframe) combinations where the per-pair !compsim split showed it holds up.
_ENTRY_BLOCK_DEFAULTS = {"a_long": "allow", "a_short": "allow", "u_long": "block_trend", "u_short": "allow"}
_ENTRY_BLOCK_OVERRIDES_DEFAULTS = {
    "ETH/USDT": {"1h": {"u_long": "allow"}},
    "BTC/USDT": {"4h": {"u_long": "allow"}},
}

def load_entry_block() -> dict:
    data = safe_json_load(ENTRY_BLOCK_FILE, {})
    out = dict(_ENTRY_BLOCK_DEFAULTS) if not os.path.exists(ENTRY_BLOCK_FILE) else {k: "allow" for k in ENTRY_BLOCK_KEYS}
    if isinstance(data, dict):
        for k in ENTRY_BLOCK_KEYS:
            if data.get(k) in ENTRY_BLOCK_MODES:
                out[k] = data[k]
    return out

def load_entry_block_overrides() -> dict:
    if not os.path.exists(ENTRY_BLOCK_FILE):
        return _clean_entry_block_overrides(_ENTRY_BLOCK_OVERRIDES_DEFAULTS)
    data = safe_json_load(ENTRY_BLOCK_FILE, {})
    if isinstance(data, dict):
        return _clean_entry_block_overrides(data.get(ENTRY_BLOCK_OVERRIDES_KEY))
    return {}

def save_entry_block(modes: Optional[dict] = None):
    """Writes the global modes and the per pair/timeframe overrides to
    entry_block.json (one file; the overrides sit under "overrides")."""
    with _entry_block_lock:
        src = ENTRY_BLOCK if modes is None else modes
        payload = {k: src.get(k, "allow") for k in ENTRY_BLOCK_KEYS}
        payload[ENTRY_BLOCK_OVERRIDES_KEY] = _clean_entry_block_overrides(ENTRY_BLOCK_OVERRIDES)
        safe_json_save(ENTRY_BLOCK_FILE, payload)

ENTRY_BLOCK = load_entry_block()
ENTRY_BLOCK_OVERRIDES = load_entry_block_overrides()

def entry_block_mode(key: str, ticker: Optional[str] = None, timeframe: Optional[str] = None) -> str:
    """Mode in force for one track+side (`key` like "u_long"): the (ticker,
    timeframe) override if there is one, else the global mode."""
    if ticker and timeframe:
        over = ENTRY_BLOCK_OVERRIDES.get(ticker, {}).get(timeframe, {}).get(key)
        if over in ENTRY_BLOCK_MODES:
            return over
    return ENTRY_BLOCK.get(key, "allow")

def set_entry_block_override(ticker: str, timeframe: str, key: str, mode: Optional[str]) -> bool:
    """Sets (mode in ENTRY_BLOCK_MODES) or clears (mode None -> inherit the global
    mode) one override and saves. Raises ValueError on a bad key / mode /
    timeframe. Returns True if anything changed."""
    if key not in ENTRY_BLOCK_KEYS:
        raise ValueError(f"key must be one of {list(ENTRY_BLOCK_KEYS)}")
    if mode is not None and mode not in ENTRY_BLOCK_MODES:
        raise ValueError(f"mode must be one of {list(ENTRY_BLOCK_MODES)} or inherit")
    if timeframe not in TIMEFRAMES:
        raise ValueError(f"timeframe must be one of {list(TIMEFRAMES)}")
    if not ticker:
        raise ValueError("ticker is required")
    with _entry_block_lock:
        cur = ENTRY_BLOCK_OVERRIDES.get(ticker, {}).get(timeframe, {}).get(key)
        if cur == mode:
            return False
        if mode is None:
            tf_map = ENTRY_BLOCK_OVERRIDES.get(ticker, {}).get(timeframe, {})
            tf_map.pop(key, None)
            if not tf_map:
                ENTRY_BLOCK_OVERRIDES.get(ticker, {}).pop(timeframe, None)
            if ticker in ENTRY_BLOCK_OVERRIDES and not ENTRY_BLOCK_OVERRIDES[ticker]:
                ENTRY_BLOCK_OVERRIDES.pop(ticker, None)
        else:
            ENTRY_BLOCK_OVERRIDES.setdefault(ticker, {}).setdefault(timeframe, {})[key] = mode
    save_entry_block()
    return True

def entry_block_overrides_copy() -> dict:
    with _entry_block_lock:
        return {t: {tf: dict(m) for tf, m in tfs.items()} for t, tfs in ENTRY_BLOCK_OVERRIDES.items()}

def is_entry_blocked(track: str, side: str, regime: str,
                     ticker: Optional[str] = None, timeframe: Optional[str] = None) -> bool:
    """True if opening `track`/`side` is switched off for the current regime.
    With ticker + timeframe a per pair/timeframe override wins over the global
    mode. Reads the dicts at call time, so a Settings change applies on the next
    scan without a restart."""
    mode = entry_block_mode(f"{track}_{side}", ticker, timeframe)
    if mode == "block_all":
        return True
    return mode == "block_trend" and regime == "TREND"

# =====================================================================
# 📉  LOW-VOLUME (THIN-LIQUIDITY) ENTRY GATE
# =====================================================================
# Blocks NEW entries while the volume of the signal bar is far below what is
# normal for the pair/timeframe (weekends, holidays, dead hours - thin books are
# easy to push around and breakouts fail more often). The metric and its
# reasoning are in volume_gate.py: ratio = quote volume of the signal bar /
# median quote volume of the prior `baseline_days` on the same timeframe.
#
# Stored in one JSON file:
#   enabled        - master switch (ON by default)
#   metric         - default volume metric (volume_gate.METRICS: bar / smooth /
#                    thin / how); all read "high = liquid"
#   threshold      - default minimum value; below it the entry is blocked
#   baseline_days  - length of the baseline window
#   overrides      - {ticker: {tf: {"metric": m, "threshold": t}}} pinned by the
#                    auto-tuner (!volfit / POST /api/volfit); threshold 0.0 = gate
#                    OFF for that pair/tf. (Old files hold a bare number = the
#                    "bar" metric; it is read as such.)
#   previous       - the overrides before the last apply (for revert)
#   applied_at / meta - when and on what evidence the overrides were applied
#
# Applied in check_signals() as an extra entry block: a blocked signal opens
# nothing and is stored as a SHADOW record (blocked_by="low_volume"), so its
# outcome stays measurable. Live only - backtest_history() does not apply it
# (the sims keep showing the unfiltered picture); the auto-tuner reads the
# ratio of every trigger from the trigger table instead.
VOLUME_GATE_FILE = os.path.join(DATA_DIR, "volume_filter.json")
VOLUME_GATE_DEFAULT_THRESHOLD = 0.4
VOLUME_GATE_DEFAULT_BASELINE_DAYS = 60
VOLUME_GATE_DEFAULT_ENABLED = True
# Pins used when volume_filter.json does not exist yet (threshold 0.0 = gate OFF for that pair/tf).
VOLUME_GATE_DEFAULT_OVERRIDES = {
    "BTC/USDT": {"1h": {"metric": "thin", "threshold": 0.7}, "4h": {"metric": "bar", "threshold": 0.0}},
    "ETH/USDT": {"1h": {"metric": "bar", "threshold": 0.0}, "4h": {"metric": "bar", "threshold": 0.0}},
}
VOLUME_GATE_METRICS = ("bar", "smooth", "thin", "how")  # keep in step with volume_gate.METRICS
VOLUME_GATE_DEFAULT_METRIC = "bar"
VOLUME_GATE_THRESHOLD_RANGE = (0.0, 5.0)
VOLUME_GATE_BASELINE_RANGE = (3, 60)

# Auto-tuner (!volfit / POST /api/volfit, signals.run_volume_autotune) - reuses the
# AUTOTUNE_* fee / train fraction / noise multiples defined below.
VOLFIT_GRID_MIN = 0.30
VOLFIT_GRID_MAX = 0.90
VOLFIT_GRID_STEP = 0.05
VOLFIT_MIN_BLOCKED_TRAIN = 10   # a threshold must block at least this many trades in the train window...
VOLFIT_MIN_BLOCKED_TEST = 4     # ...and this many in the test window, or it cannot be judged
VOLFIT_MIN_TEST_GAIN_SE = 1.0   # the test window must confirm the gain by this many standard errors (stricter than AUTOTUNE_MIN_TEST_GAIN_SE: ~13 thresholds are tried)
VOLFIT_METRIC_SE_STEP = 0.25    # every extra metric tried raises both the train and the test noise multiple by this much (multiple-comparison cost)
VOLFIT_NEAR_BEST_SHARE = 0.8    # among eligible thresholds take the lowest one within this share of the best 3-point-average gain

_volume_gate_lock = threading.RLock()


def _clean_rule(v):
    """A pin -> {"metric", "threshold"} or None. A bare number is the legacy form
    (the "bar" metric)."""
    lo, hi = VOLUME_GATE_THRESHOLD_RANGE
    metric = VOLUME_GATE_DEFAULT_METRIC
    if isinstance(v, dict):
        metric = v.get("metric", VOLUME_GATE_DEFAULT_METRIC)
        v = v.get("threshold")
        if metric not in VOLUME_GATE_METRICS:
            return None
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    f = float(v)
    if f == f and lo <= f <= hi:
        return {"metric": metric, "threshold": round(f, 4)}
    return None


def _clean_volume_thresholds(raw) -> dict:
    """{ticker: {tf: {"metric", "threshold"}}} with only valid rules inside."""
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for tk, tfs in raw.items():
        if not isinstance(tfs, dict):
            continue
        for tf, v in tfs.items():
            rule = _clean_rule(v)
            if rule:
                out.setdefault(str(tk), {})[str(tf)] = rule
    return out


def load_volume_gate() -> dict:
    first_boot = not os.path.exists(VOLUME_GATE_FILE)
    data = safe_json_load(VOLUME_GATE_FILE, {})
    if not isinstance(data, dict):
        data = {}
    if first_boot:
        data = {"overrides": VOLUME_GATE_DEFAULT_OVERRIDES}
    lo, hi = VOLUME_GATE_THRESHOLD_RANGE
    thr = data.get("threshold")
    if isinstance(thr, bool) or not isinstance(thr, (int, float)) or not (lo <= float(thr) <= hi):
        thr = VOLUME_GATE_DEFAULT_THRESHOLD
    days = data.get("baseline_days")
    blo, bhi = VOLUME_GATE_BASELINE_RANGE
    if isinstance(days, bool) or not isinstance(days, int) or not (blo <= days <= bhi):
        days = VOLUME_GATE_DEFAULT_BASELINE_DAYS
    metric = data.get("metric")
    if metric not in VOLUME_GATE_METRICS:
        metric = VOLUME_GATE_DEFAULT_METRIC
    applied = data.get("applied_at")
    meta = data.get("meta")
    return {
        "enabled": data.get("enabled", VOLUME_GATE_DEFAULT_ENABLED) is True,
        "metric": metric,
        "threshold": float(thr),
        "baseline_days": int(days),
        "overrides": _clean_volume_thresholds(data.get("overrides")),
        "previous": _clean_volume_thresholds(data.get("previous")),
        "applied_at": applied if isinstance(applied, (int, float)) and not isinstance(applied, bool) else 0,
        "meta": meta if isinstance(meta, dict) else {},
    }


# Mutated IN PLACE by the setters below (the web endpoint / Discord command), so
# check_signals() - which reads it at call time - sees a change on the next scan.
VOLUME_GATE = load_volume_gate()


def _save_volume_gate():
    safe_json_save(VOLUME_GATE_FILE, VOLUME_GATE)


def get_volume_gate() -> dict:
    with _volume_gate_lock:
        return copy.deepcopy(VOLUME_GATE)


def volume_gate_rule(ticker: Optional[str], timeframe: Optional[str]) -> Tuple[str, float]:
    """(metric, minimum value) in force for one (ticker, tf): the auto-tuner's pin
    if any (threshold 0.0 = off for that pair/tf), else the global default. Does NOT
    look at `enabled`."""
    with _volume_gate_lock:
        pinned = VOLUME_GATE["overrides"].get(ticker, {}).get(timeframe) if ticker and timeframe else None
        if pinned:
            return pinned["metric"], float(pinned["threshold"])
        return VOLUME_GATE["metric"], float(VOLUME_GATE["threshold"])


def set_volume_gate(enabled: Optional[bool] = None, threshold: Optional[float] = None,
                    baseline_days: Optional[int] = None, metric: Optional[str] = None) -> dict:
    """Updates the global switch / default threshold / baseline window / default
    metric (None = leave as is). Raises ValueError on an invalid value. Returns the
    settings afterwards."""
    with _volume_gate_lock:
        if metric is not None and metric not in VOLUME_GATE_METRICS:
            raise ValueError(f"metric must be one of {', '.join(VOLUME_GATE_METRICS)}")
        if threshold is not None:
            lo, hi = VOLUME_GATE_THRESHOLD_RANGE
            if isinstance(threshold, bool) or not (lo <= float(threshold) <= hi):
                raise ValueError(f"threshold must be between {lo} and {hi}")
        if baseline_days is not None:
            blo, bhi = VOLUME_GATE_BASELINE_RANGE
            if isinstance(baseline_days, bool) or int(baseline_days) != baseline_days or not (blo <= int(baseline_days) <= bhi):
                raise ValueError(f"baseline_days must be a whole number between {blo} and {bhi}")
        if enabled is not None:
            VOLUME_GATE["enabled"] = bool(enabled)
        if metric is not None:
            VOLUME_GATE["metric"] = metric
        if threshold is not None:
            VOLUME_GATE["threshold"] = round(float(threshold), 4)
        if baseline_days is not None:
            VOLUME_GATE["baseline_days"] = int(baseline_days)
        _save_volume_gate()
        return copy.deepcopy(VOLUME_GATE)


def apply_volume_thresholds(new_map: dict, meta: Optional[dict] = None):
    """Merges the auto-tuner's {ticker: {tf: {"metric", "threshold"}}} (a bare number
    = the "bar" metric) into the pins (keeping the
    state before it for revert). Entries of other pairs/timeframes are untouched."""
    clean = _clean_volume_thresholds(new_map)
    with _volume_gate_lock:
        VOLUME_GATE["previous"] = copy.deepcopy(VOLUME_GATE["overrides"])
        for tk, tfs in clean.items():
            for tf, rule in tfs.items():
                VOLUME_GATE["overrides"].setdefault(tk, {})[tf] = rule
                if meta and tk in meta and tf in meta[tk]:
                    VOLUME_GATE["meta"].setdefault(tk, {})[tf] = meta[tk][tf]
        VOLUME_GATE["applied_at"] = int(time.time())
        _save_volume_gate()


def revert_volume_thresholds() -> bool:
    with _volume_gate_lock:
        if not VOLUME_GATE["previous"] and not VOLUME_GATE["overrides"]:
            return False
        VOLUME_GATE["overrides"], VOLUME_GATE["previous"] = VOLUME_GATE["previous"], VOLUME_GATE["overrides"]
        VOLUME_GATE["applied_at"] = int(time.time())
        _save_volume_gate()
        return True


def clear_volume_thresholds():
    """Drops every pin - all pairs/timeframes use the default threshold again."""
    with _volume_gate_lock:
        VOLUME_GATE["previous"] = copy.deepcopy(VOLUME_GATE["overrides"])
        VOLUME_GATE["overrides"] = {}
        VOLUME_GATE["meta"] = {}
        VOLUME_GATE["applied_at"] = int(time.time())
        _save_volume_gate()


def drop_ticker_volume_thresholds(ticker: str) -> bool:
    """Housekeeping when a pair is removed from scanning (same reasoning as
    drop_ticker_filter_overrides): a re-add must not inherit an old tuning."""
    with _volume_gate_lock:
        found = False
        for key in ("overrides", "previous", "meta"):
            if VOLUME_GATE[key].pop(ticker, None) is not None:
                found = True
        if found:
            VOLUME_GATE["applied_at"] = int(time.time())
            _save_volume_gate()
        return found

# =====================================================================
# 📈  HURST ANIS-LLOYD BIAS CORRECTION
# =====================================================================
# ON  — the R/S Hurst estimate is Anis-Lloyd bias-corrected, so pure
#                 noise reads ~0.5 at any window (see indicators.py header).
# OFF (default) — legacy uncorrected estimate (noise reads ~0.58-0.61); the
#                 windows / HURST_MIN_DEVIATION tuned before the correction
#                 were calibrated on it.
# First-boot default comes from env HURST_BIAS_CORRECTION; after the first
# toggle in the web Settings the persisted value wins.
HURST_BIAS_CORRECTION_FILE = os.path.join(DATA_DIR, "hurst_bias_correction.json")

def load_hurst_bias_correction() -> bool:
    env_default = os.environ.get("HURST_BIAS_CORRECTION", "0").strip().lower() not in ("0", "false", "no", "off")
    return bool(_load_typed(HURST_BIAS_CORRECTION_FILE, {"enabled": env_default})["enabled"])

def save_hurst_bias_correction(enabled: bool):
    safe_json_save(HURST_BIAS_CORRECTION_FILE, {"enabled": bool(enabled)})

HURST_BIAS_CORRECTION = load_hurst_bias_correction()

# =====================================================================
# 🔕  DISCORD NOTIFICATIONS TOGGLE
# =====================================================================
# When off, the bot skips sending signal/TP1 messages to the Discord channel —
# the gateway connection itself stays up, so slash-commands like !status still
# work. Scanner, web dashboard, WebSocket push, and Android push notifications
# are completely unaffected — this only gates the app.bot.py channel.send() calls.
DISCORD_NOTIFICATIONS_FILE = os.path.join(DATA_DIR, "discord_notifications.json")

def load_discord_notifications_enabled() -> bool:
    return _load_typed(DISCORD_NOTIFICATIONS_FILE, {"enabled": True})["enabled"]

def save_discord_notifications_enabled(enabled: bool):
    safe_json_save(DISCORD_NOTIFICATIONS_FILE, {"enabled": bool(enabled)})

DISCORD_NOTIFICATIONS_ENABLED = load_discord_notifications_enabled()

# =====================================================================
# 🛑  SHOCK GUARD — BLOCK ENTRIES TOGGLE
# =====================================================================
# Off (default): a detected market shock only raises an alert / dashboard
# banner. On: new entries are also blocked while a shock is active
# (see shock_guard.py and check_signals()). Editable from the web Settings tab,
# takes effect on the next scan without a restart.
SHOCK_GUARD_BLOCK_ENTRIES_FILE = os.path.join(DATA_DIR, "shock_guard_block_entries.json")

def load_shock_guard_block_entries() -> bool:
    return _load_typed(SHOCK_GUARD_BLOCK_ENTRIES_FILE, {"enabled": False})["enabled"]

def save_shock_guard_block_entries(enabled: bool):
    safe_json_save(SHOCK_GUARD_BLOCK_ENTRIES_FILE, {"enabled": bool(enabled)})

SHOCK_GUARD_BLOCK_ENTRIES = load_shock_guard_block_entries()

# =====================================================================
# 🔔  SYSTEM ALERTS TOGGLE (market shock + abnormal on-chain)
# =====================================================================
# On (default): market-shock and on-chain-anomaly alerts go to Discord and
# Android push (plus the web dashboard). Off: Discord and push are skipped for
# these two alert types only - the web Status tab banner ("Abnormal market
# conditions") is built from /api/status and keeps showing them either way.
# Signal / TP1 notifications are not affected. Editable from the web Settings
# tab, takes effect immediately.
SYSTEM_ALERTS_FILE = os.path.join(DATA_DIR, "system_alerts.json")

def load_system_alerts_enabled() -> bool:
    return _load_typed(SYSTEM_ALERTS_FILE, {"enabled": False})["enabled"]

def save_system_alerts_enabled(enabled: bool):
    safe_json_save(SYSTEM_ALERTS_FILE, {"enabled": bool(enabled)})

SYSTEM_ALERTS_ENABLED = load_system_alerts_enabled()

# =====================================================================
# ⏱️  SCAN INTERVAL
# =====================================================================
# Signals only ever form on a closed bar (anti-repainting, idx=-2), so on a 1h
# timeframe a new signal can't appear more than once an hour no matter how
# often we poll. Faster polling still helps with two things: catching TP1/SL
# hits sooner (checked against the forming bar's live high/low) and fresher
# numbers in the web dashboard's topbar/pulse. 15s floor keeps a full scan
# cycle (network fetch + indicators + occasional chart render) comfortably
# inside the interval even for several pairs — benchmarked indicator compute
# time alone is ~50ms/pair-timeframe, network I/O dominates.
SCAN_INTERVAL_OPTIONS = (15, 30, 60, 180)  # seconds
SCAN_INTERVAL_FILE = os.path.join(DATA_DIR, "scan_interval.json")

def load_scan_interval() -> int:
    data = safe_json_load(SCAN_INTERVAL_FILE, {"seconds": 60})
    seconds = data.get("seconds", 60)
    return seconds if seconds in SCAN_INTERVAL_OPTIONS else 60

def save_scan_interval(seconds: int):
    if seconds not in SCAN_INTERVAL_OPTIONS:
        raise ValueError(f"scan interval must be one of {SCAN_INTERVAL_OPTIONS}, got {seconds}")
    safe_json_save(SCAN_INTERVAL_FILE, {"seconds": seconds})

SCAN_INTERVAL_SECONDS = load_scan_interval()

# =====================================================================
# ⛓️  ON-CHAIN BIAS CACHE (persisted so a restart doesn't lose it / delay it)
# =====================================================================
# The bias itself already has its own TTL logic inside onchain.py (hourly), but
# it previously lived only in a bot.py module-level variable — reset to None on
# every restart, so the web dashboard (and Discord embeds) had nothing to show
# until the next hourly refresh completed. Persisting it means a restart just
# picks up wherever it left off.
ONCHAIN_BIAS_CACHE_FILE = os.path.join(DATA_DIR, "onchain_bias_cache.json")

def load_onchain_bias_cache() -> dict:
    """Returns {"bias": dict|None, "last_fetch": float}."""
    import storage  # lazy: storage imports this module
    return storage.doc_load("onchain_bias_cache", {"bias": None, "last_fetch": 0.0}, ONCHAIN_BIAS_CACHE_FILE)

def save_onchain_bias_cache(bias: Optional[dict], last_fetch: float):
    import storage
    storage.doc_save("onchain_bias_cache", {"bias": bias, "last_fetch": last_fetch})

# =====================================================================
# 🎨  CHART COLORS (web UI + !chart) — configurable from Settings
# =====================================================================
COLORS_FILE = os.path.join(DATA_DIR, "chart_colors.json")
_COLOR_DEFAULTS = {
    "frama": "#e8a33d",
    "bb": "#1a75ff",
    "support": "#3df5e9",
    "resistance": "#d6d6d6",
    "poc": "#e6c619",
    "mfi_line": "#4f80f3",
    "mfi_overbought": "#f50a31",
    "mfi_oversold": "#12f321",
    "candle_up": "#45d0a5",
    "candle_down": "#f2637a",
    "tp_line": "#3cdf01",
    "sl_line": "#ff0000",
    "signal_long": "#45d0a5",
    "signal_short": "#f2637a",
    # 🆕 Nadaraya-Watson Envelope on the web TA tab
    "nwe_upper": "#4fbf8b",
    "nwe_lower": "#d70909",
    "nwe_mid": "#8b93a1",
    # 🆕 Supertrend on the web TA tab
    "supertrend_up": "#4dd043",
    "supertrend_down": "#fb4160",
    # 🆕 RSI line on the web TA tab
    "rsi_line": "#8b5cf6",
    # 🆕 user-drawn horizontal lines on the web Chart tab
    "user_line": "#4aa3ff",
}

def load_colors() -> dict:
    data = safe_json_load(COLORS_FILE, _COLOR_DEFAULTS)
    out = dict(_COLOR_DEFAULTS)
    for k, v in data.items():
        # known keys only, and only #RRGGBB (what the web endpoint accepts)
        if k in _COLOR_DEFAULTS and isinstance(v, str) and len(v) == 7 and v[0] == "#" \
                and all(c in "0123456789abcdefABCDEF" for c in v[1:]):
            out[k] = v
        elif k in _COLOR_DEFAULTS:
            logger.error(f"[CONFIG] chart_colors.json[{k!r}]={v!r} is not #RRGGBB — using default")
    return out

def save_colors(data: dict):
    safe_json_save(COLORS_FILE, data)

CHART_COLORS: dict = load_colors()

# =====================================================================
# 📏  USER HORIZONTAL LINES (web Chart tab)
# =====================================================================
# Lines the user drops on the chart (drag vertically or type a price). One list per pair, shared by every
# timeframe and every device (stored server-side, pushed to other open dashboards). VISUAL ONLY.
CHART_LINES_FILE = os.path.join(DATA_DIR, "chart_lines.json")
CHART_LINES_MAX = 20     # per pair
CHART_LINE_TITLE_MAX = 32
CHART_LINE_WIDTHS = (1, 2, 3, 4)
CHART_LINE_STYLES = ("solid", "dashed", "dotted")

def load_chart_lines() -> dict:
    raw = safe_json_load(CHART_LINES_FILE, {})
    out: dict = {}
    if not isinstance(raw, dict):
        return out
    for ticker, lines in raw.items():
        good = []
        for l in (lines if isinstance(lines, list) else []):
            try:
                price = float(l["price"])
                lid = str(l["id"])
            except (KeyError, TypeError, ValueError):
                continue
            if math.isfinite(price) and price > 0 and lid:
                item = {"id": lid, "price": price}
                color, title = l.get("color"), l.get("title")
                if isinstance(color, str) and len(color) == 7 and color[0] == "#" \
                        and all(c in "0123456789abcdefABCDEF" for c in color[1:]):
                    item["color"] = color
                if isinstance(title, str) and title.strip():
                    item["title"] = title.strip()[:CHART_LINE_TITLE_MAX]
                if l.get("width") in CHART_LINE_WIDTHS:
                    item["width"] = int(l["width"])
                if l.get("style") in CHART_LINE_STYLES:
                    item["style"] = l["style"]
                good.append(item)
        if good:
            out[str(ticker)] = good[:CHART_LINES_MAX]
    return out

def save_chart_lines(data: dict):
    safe_json_save(CHART_LINES_FILE, data)

CHART_LINES: dict = load_chart_lines()

# =====================================================================
# 📱  REGISTERED DEVICES (Android push, FCM tokens)
# =====================================================================
DEVICES_FILE = os.path.join(DATA_DIR, "devices.json")

def load_devices() -> dict:
    """{fcm_token: {"device_name": str, "registered_at": iso str}}"""
    import storage
    return storage.doc_load("devices", {}, DEVICES_FILE)

def save_devices(data: dict):
    import storage
    storage.doc_save("devices", data)

# =====================================================================
# 🎯  ADAPTIVE TP
# =====================================================================
SIGNAL_HISTORY_LIMIT = 25
# How many records signals_history.json keeps PER SIDE of every pair/timeframe.
# 0 = automatic: 3 x SIGNAL_HISTORY_LIMIT (the historical behaviour: the last
# LIMIT records calibrate adaptive TP/SL, the ones before them are only the
# baseline for the hit-rate feedback loop). A larger value lets a deepened
# history (Backup tab -> backtest backfill) stay stored; the calibration window
# itself (SIGNAL_HISTORY_LIMIT) is NOT changed by it.
SIGNAL_HISTORY_KEEP = 200


def history_keep() -> int:
    """Effective per-side cap of stored history records (never below the
    automatic 3 x SIGNAL_HISTORY_LIMIT). Read at call time - both values are
    live-editable."""
    return max(SIGNAL_HISTORY_LIMIT * 3, int(SIGNAL_HISTORY_KEEP or 0))


TP_PERCENTILE = 0.75
SAFE_TP_PERCENTILE = 0.58
USE_SAFE_TP = True
MIN_TP_PCT = 0.3
MAX_TP_PCT = 8.0
MAX_HOLD_BARS = 20

# =====================================================================
# 🛑  ADAPTIVE SL (based on historical MAE)
# =====================================================================
SL_ADAPTIVE_ENABLED   = True    # Enable adaptive SL
SL_MAE_PERCENTILE     = 0.85    # MAE percentile (85% — covers most retraces)
SL_MAE_BUFFER         = 0.002   # Extra margin added on top of the percentile (0.2%)
SL_MIN_HISTORY        = 10      # Minimum winning trades to activate adaptive SL
# 🆕 REMOVED (dead code cleanup): SL_FALLBACK_PCT = 0.015 used to sit here
# — defined but never read anywhere in the codebase.
# 🆕 FIX: TP has an ATR cap (calculate_adaptive_tp), the adaptive SL didn't —
# an unbounded MAE percentile could give an unreasonably wide stop on outliers in the history.
SL_MAX_ATR_MULT        = 4.0    # Adaptive SL can't be farther than 4×ATR from entry
# 🆕 FIX (Kimi review #10): this used to be hardcoded as entry*0.999/entry*1.001
# directly in calculate_adaptive_sl — this is the MINIMUM SL distance from
# entry (a floor, not a cap): if the adaptive MAE said to put SL at 0.03%, it
# still got pushed out to 0.1%. That can be suboptimal on low-volatility
# altcoins — moved into config so it can be tuned without editing code.
SL_MIN_DISTANCE_PCT    = 0.001   # Minimum SL distance from entry (0.1%)

# 🆕 ENTRY GUARD (live only): do not open a position when the still-forming bar
# has ALREADY traded through the new SL. The entry price is the close of the last
# closed bar, but the scan that opens the trade can run a minute or more into the
# next bar; if price crashed through the stop in that gap, the entry was never
# reachable and the 1m intrabar replay (which starts at the forming bar's open)
# would book the trade as an instant SL loss. Backtest/shadow are unaffected.
ENTRY_FORMING_BAR_GUARD = True

# 🆕 TP FEEDBACK LOOP — auto-adjustment based on the real hit rate
TP_HIT_RATE_TARGET = 0.35      # Target TP hit rate (35%)
TP_AUTO_ADJUST = True          # Enable percentile auto-adjustment
# Which hit rate the percentile feedback loop measures.
#   "tp1": share of exits that reached TP1 (exit_type tp or sl_after_tp1).
#   "tp2" (legacy): share of exits that reached TP2 (sl_after_tp1 counts 0.5).
# The percentile this loop adjusts sets TP1, but live TP2 is max(tp1, MIN_RR*R) and is then
# cut further by apply_tp_obstacle_cap (which backtest records are NOT trained with), so the
# "tp2" metric sits structurally below what the TP1 distribution implies and keeps pulling
# the percentile down. "tp1" measures the level the percentile actually moves.
TP_HIT_RATE_METRIC = "tp1"
# True: the target is not a hand-picked number but the hit rate this ticker/tf/side achieved
# BEFORE the recent SIGNAL_HISTORY_LIMIT window (so the loop only corrects drift against the
# series' own baseline). TP_HIT_RATE_TARGET is then ignored. False: use TP_HIT_RATE_TARGET
# (a fixed value is only meaningful for one specific metric — 35% was chosen for "tp2").
TP_HIT_RATE_TARGET_AUTO = True
TP_AUTO_TARGET_MIN_BASELINE = 15   # older exits required to trust the baseline; fewer = no adjustment
TP_CAPTURE_RATE = 0.70         # Realistic MFE capture rate (0.5-0.8)
TP_ADJUST_MIN_PCT = 0.30       # Minimum percentile after adjustment
TP_ADJUST_MAX_PCT = 0.85       # Maximum percentile after adjustment

# TP config persistence
TP_CONFIG_FILE = os.path.join(DATA_DIR, "tp_config.json")

def load_tp_config():
    """Loads the TP config from file.

    🆕 FIX: values are validated (type + range) per key — a hand-edited
    tp_percentile of 75 instead of 0.75, or a string, used to be loaded
    verbatim and then blow up (or silently produce nonsense TPs) inside the
    percentile maths on the first signal."""
    global TP_PERCENTILE, SAFE_TP_PERCENTILE, USE_SAFE_TP, SIGNAL_HISTORY_LIMIT, SIGNAL_HISTORY_KEEP
    global TP_HIT_RATE_TARGET, TP_AUTO_ADJUST, TP_CAPTURE_RATE
    global TP_ADJUST_MIN_PCT, TP_ADJUST_MAX_PCT
    data = safe_json_load(TP_CONFIG_FILE, {})
    if not data:
        return

    def pick(key, default, lo=None, hi=None):
        if key not in data:
            return default
        v = _coerce_like(key, data[key], default, "tp_config.json")
        if v is not default and lo is not None and not (lo <= v <= hi):
            logger.error(f"[CONFIG] tp_config.json[{key!r}]={v!r} outside {lo}..{hi} — using default {default!r}")
            return default
        return v

    TP_PERCENTILE        = pick("tp_percentile",        TP_PERCENTILE,        0.10, 0.99)
    SAFE_TP_PERCENTILE   = pick("safe_tp_percentile",   SAFE_TP_PERCENTILE,   0.10, 0.99)
    USE_SAFE_TP          = pick("use_safe_tp",          USE_SAFE_TP)
    SIGNAL_HISTORY_LIMIT = pick("signal_history_limit", SIGNAL_HISTORY_LIMIT, 5, 200)
    SIGNAL_HISTORY_KEEP  = pick("signal_history_keep",  SIGNAL_HISTORY_KEEP,  0, 2000)
    TP_HIT_RATE_TARGET   = pick("tp_hit_rate_target",   TP_HIT_RATE_TARGET,   0.01, 0.99)
    TP_AUTO_ADJUST       = pick("tp_auto_adjust",       TP_AUTO_ADJUST)
    TP_CAPTURE_RATE      = pick("tp_capture_rate",      TP_CAPTURE_RATE,      0.10, 1.0)
    TP_ADJUST_MIN_PCT    = pick("tp_adjust_min_pct",    TP_ADJUST_MIN_PCT,    0.05, 0.99)
    TP_ADJUST_MAX_PCT    = pick("tp_adjust_max_pct",    TP_ADJUST_MAX_PCT,    0.05, 0.99)
    if TP_ADJUST_MIN_PCT > TP_ADJUST_MAX_PCT:
        logger.error("[CONFIG] tp_config.json: tp_adjust_min_pct > tp_adjust_max_pct — using defaults for both")
        TP_ADJUST_MIN_PCT, TP_ADJUST_MAX_PCT = 0.30, 0.85

def save_tp_config():
    """Saves the current TP config to file."""
    safe_json_save(TP_CONFIG_FILE, {
        "tp_percentile":        TP_PERCENTILE,
        "safe_tp_percentile":   SAFE_TP_PERCENTILE,
        "use_safe_tp":          USE_SAFE_TP,
        "signal_history_limit": SIGNAL_HISTORY_LIMIT,
        "signal_history_keep":  SIGNAL_HISTORY_KEEP,
        "tp_hit_rate_target":   TP_HIT_RATE_TARGET,
        "tp_auto_adjust":       TP_AUTO_ADJUST,
        "tp_capture_rate":      TP_CAPTURE_RATE,
        "tp_adjust_min_pct":    TP_ADJUST_MIN_PCT,
        "tp_adjust_max_pct":    TP_ADJUST_MAX_PCT,
    })

# Load on startup
load_tp_config()

# =====================================================================
# 🎛️  TRADE PARAMETERS — risk per trade + time stop (editable in web Settings)
# =====================================================================
# TARGET_RISK_DEP (default 5.0, "risk % of deposit") and MAX_HOLD_BARS
# (default 20) used to be plain hardcoded constants. They are now persisted in
# trade_params.json and changed live from the web Settings tab. Every reader
# must access them as _cfg.TARGET_RISK_DEP / _cfg.MAX_HOLD_BARS at the call
# site — a bare `from config import TARGET_RISK_DEP` would keep a stale copy.
#
# TARGET_RISK_DEP drives leverage for NEW positions:
#     lev = int(TARGET_RISK_DEP / SL distance in ATR (1..3.5)), capped by MAX_ALLOWED_LEV
# MAX_HOLD_BARS is the time stop: a trade still open after this many bars is
# force-closed as "cancelled" (also the horizon for shadow/backtest tracking).
TRADE_PARAMS_FILE = os.path.join(DATA_DIR, "trade_params.json")
TARGET_RISK_DEP_BOUNDS = (1.0, 20.0)
MAX_HOLD_BARS_BOUNDS = (2, 100)

def load_trade_params():
    global TARGET_RISK_DEP, MAX_HOLD_BARS
    d = _load_typed(TRADE_PARAMS_FILE, {
        "target_risk_dep": float(TARGET_RISK_DEP),
        "max_hold_bars": int(MAX_HOLD_BARS),
    })
    lo, hi = TARGET_RISK_DEP_BOUNDS
    if lo <= d["target_risk_dep"] <= hi:
        TARGET_RISK_DEP = d["target_risk_dep"]
    else:
        logger.error(f"[CONFIG] trade_params.json target_risk_dep={d['target_risk_dep']!r} outside {lo}..{hi} — using default {TARGET_RISK_DEP}")
    lo, hi = MAX_HOLD_BARS_BOUNDS
    if lo <= d["max_hold_bars"] <= hi:
        MAX_HOLD_BARS = d["max_hold_bars"]
    else:
        logger.error(f"[CONFIG] trade_params.json max_hold_bars={d['max_hold_bars']!r} outside {lo}..{hi} — using default {MAX_HOLD_BARS}")

def save_trade_params():
    safe_json_save(TRADE_PARAMS_FILE, {
        "target_risk_dep": TARGET_RISK_DEP,
        "max_hold_bars": MAX_HOLD_BARS,
    })

load_trade_params()

# =====================================================================
# 🕯️  HEIKIN ASHI FOR UT BOT
# =====================================================================
UT_HA_FILE = os.path.join(DATA_DIR, "ut_ha.json")

def load_ut_ha() -> bool:
    return _load_typed(UT_HA_FILE, {"ut_heikin_ashi": True})["ut_heikin_ashi"]

def save_ut_ha(enabled: bool):
    safe_json_save(UT_HA_FILE, {"ut_heikin_ashi": enabled})

UT_HEIKIN_ASHI = load_ut_ha()

# =====================================================================
# 🧬  HTF BIAS
# =====================================================================
HTF_FILE = os.path.join(DATA_DIR, "htf_bias.json")
HTF_CACHE_TTL_SECONDS = 300

def load_htf() -> str:
    # same list the web/Discord setters accept — anything else would make every
    # HTF fetch fail on an unknown timeframe
    htf = _load_typed(HTF_FILE, {"htf": "1d"})["htf"].strip().lower()
    if htf not in ("1d", "4h", "2h", "6h", "12h", "1w", "3d"):
        logger.error(f"[CONFIG] htf_bias.json htf={htf!r} is not a supported timeframe — using 1d")
        return "1d"
    return htf

# Every HTF the setters accept (same list as the web/Discord validation).
HTF_VALID = ("2h", "4h", "6h", "12h", "1d", "3d", "1w")
_TF_UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}

def tf_seconds(tf: str) -> int:
    """'15m' -> 900, '4h' -> 14400, '1d' -> 86400 (0 for anything unparsable)."""
    try:
        return int(tf[:-1]) * _TF_UNIT_SECONDS[tf[-1]]
    except (ValueError, KeyError, IndexError, TypeError):
        return 0

def htf_valid_for(tf: str, htf: str) -> bool:
    """A supported HTF that is strictly longer than the trading timeframe."""
    return htf in HTF_VALID and tf_seconds(htf) > tf_seconds(tf) > 0

_DEFAULT_HTF_BY_TF = {"1h": "4h"}   # used when htf_bias.json does not exist yet

def load_htf_by_tf() -> dict:
    """Per-timeframe HTF overrides ({"1h": "4h"}) from the "by_tf" key of htf_bias.json.
    Entries that are not a supported HTF longer than their timeframe are dropped."""
    if not os.path.exists(HTF_FILE):
        return dict(_DEFAULT_HTF_BY_TF)
    raw = safe_json_load(HTF_FILE, {}).get("by_tf")
    out = {}
    if isinstance(raw, dict):
        for tf, htf in raw.items():
            tf_s, htf_s = str(tf).strip().lower(), str(htf).strip().lower()
            if htf_valid_for(tf_s, htf_s):
                out[tf_s] = htf_s
            else:
                logger.error(f"[CONFIG] htf_bias.json by_tf {tf!r}: {htf!r} is not a supported HTF longer than {tf!r} — ignored")
    return out

def save_htf(htf: str):
    safe_json_save(HTF_FILE, {"htf": htf, "by_tf": dict(HTF_BY_TF)})

def save_htf_by_tf(by_tf: dict):
    safe_json_save(HTF_FILE, {"htf": HTF_BIAS, "by_tf": dict(by_tf)})

HTF_BIAS = load_htf()
# Timeframes that look at a different HTF than HTF_BIAS (e.g. {"1h": "4h"}): `!htfsim` showed 1h
# trades do better against a 4h HTF than against the global 1d. Mutated in place by the setters.
HTF_BY_TF = load_htf_by_tf()

def htf_for(tf: str) -> str:
    """The HTF the HTF filter / HTF bias of this trading timeframe looks at."""
    return HTF_BY_TF.get(tf) or HTF_BIAS

def htf_summary() -> str:
    """'1D' or '1D (1h→4h, 2h→6h)' for logs and status lines."""
    if not HTF_BY_TF:
        return HTF_BIAS.upper()
    return f"{HTF_BIAS.upper()} (" + ", ".join(f"{tf}→{h}" for tf, h in HTF_BY_TF.items()) + ")"

# =====================================================================
# 📡  TRADING MODE
# =====================================================================
MODE_FILE = os.path.join(DATA_DIR, "mode.json")

def load_mode() -> str:
    mode = _load_typed(MODE_FILE, {"mode": "futures"})["mode"].strip().lower()
    if mode not in ("spot", "futures"):
        logger.error(f"[CONFIG] mode.json mode={mode!r} invalid — using futures")
        return "futures"
    return mode

def save_mode(mode: str):
    safe_json_save(MODE_FILE, {"mode": mode})

MARKET_MODE = load_mode()

# =====================================================================
# 📊  HISTORY FILES
# =====================================================================
SIGNALS_HISTORY_FILE = os.path.join(DATA_DIR, "signals_history.json")

# 🆕 Backups of signals_history.json (history_backup.py, web "Backup" tab,
# Discord !backup/!backups/!restore). Lives next to the history file, so it is
# on the same volume: protects against a bad reset/merge, not against losing
# the volume itself - use the tab's Download button for an off-box copy.
HISTORY_BACKUP_DIR = os.path.join(DATA_DIR, "backups")
HISTORY_BACKUP_KEEP_AUTO = 30        # newest automatic/safety backups kept; manual ones are never auto-deleted
HISTORY_BACKUP_INTERVAL_HOURS = 12   # periodic automatic backup (skipped when nothing changed since the last one)

# 🆕 Snapshot of bot.state (active positions a_active_trade/u_active_trade,
# etc.) — separate from signals_history.json. Signal history already survived
# restarts before; but the fact that "this position is still open, here's its
# TP/SL/tp1_hit" only lived in the process's memory and was lost on every
# container restart. See state.py.
BOT_STATE_FILE = os.path.join(DATA_DIR, "bot_state_snapshot.json")
