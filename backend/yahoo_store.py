"""
Shared Yahoo Finance data store (yfinance-backed).

Why this exists
---------------
Yahoo now rejects plain `requests` calls to its chart API (HTTP 429), so the
old code paid retry/backoff penalties on every fetch and then fell back to a
slow per-symbol yfinance call. This module:

  * keeps ~2 years of daily OHLCV for every ticker in memory, bulk-loaded at
    startup with a thread pool, and refreshed in the background
    (stale-while-revalidate) so requests almost never wait on the network;
  * serves `yfinance.Ticker.history()` daily calls from that store (patched
    globally), so every analytics module benefits without code changes;
  * provides a drop-in `requests.Session`-like object (`YahooSession`) that
    answers `.../v8/finance/chart/<sym>` URLs from the store and forwards other
    Yahoo URLs (quoteSummary, etc.) through yfinance's own fetcher.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any, Dict, Iterable, Optional
from urllib.parse import unquote, urlparse, parse_qs

import numpy as np
import pandas as pd
import requests
import yfinance as yf

logger = logging.getLogger("yahoo_store")

# Original, unpatched yfinance history (captured before we patch it).
_ORIG_HISTORY = yf.Ticker.history

STORE_PERIOD = "5y"
# Daily bars are refreshed in the background once older than this.
FRESH_MARKET_SECS = 60        # during NSE market hours
FRESH_OFF_SECS = 30 * 60      # outside market hours
PASSTHROUGH_TTL = 10 * 60     # cache for non-daily / unusual history() calls
PASSTHROUGH_TTL_INTRADAY = 60

_PERIOD_OFFSETS = {
    "1d": pd.DateOffset(days=1), "5d": pd.DateOffset(days=7),
    "1mo": pd.DateOffset(months=1), "3mo": pd.DateOffset(months=3),
    "6mo": pd.DateOffset(months=6), "1y": pd.DateOffset(years=1),
    "2y": pd.DateOffset(years=2), "5y": pd.DateOffset(years=5),
}
_ROWS_FOR_PERIOD = {"1d": 1, "5d": 5}

_daily: Dict[str, pd.DataFrame] = {}      # ticker -> unadjusted daily OHLCV (+ Adj Close, actions)
_daily_ts: Dict[str, float] = {}          # ticker -> last successful refresh
_missing: Dict[str, float] = {}           # ticker -> time we learned it has no data
_refreshing: set = set()
_lock = threading.RLock()
_pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="yf-store")
_pt_cache: Dict[Any, tuple] = {}          # passthrough cache key -> (ts, df)


def market_open_ist() -> bool:
    now = pd.Timestamp.now(tz="Asia/Kolkata")
    if now.weekday() >= 5:
        return False
    mins = now.hour * 60 + now.minute
    return 9 * 60 + 10 <= mins <= 15 * 60 + 40


def _fresh_secs() -> float:
    return FRESH_MARKET_SECS if market_open_ist() else FRESH_OFF_SECS


def _clean(df: Optional[pd.DataFrame]) -> Optional[pd.DataFrame]:
    if df is None or df.empty or "Close" not in df:
        return None
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df[df["Close"].notna()]
    return df if not df.empty else None


_rl_lock = threading.Lock()
_rl_until = 0.0          # Yahoo rate-limit back-off (history requests)
_last_bg_call = 0.0
BG_MIN_INTERVAL = 0.25   # ≤4 background refresh requests / second


def _is_rate_limit(e: Exception) -> bool:
    return "Rate" in type(e).__name__ or "429" in str(e) or "Too Many" in str(e)


class _RateLimited(Exception):
    pass


def _fetch_daily(ticker: str, period: str = STORE_PERIOD) -> Optional[pd.DataFrame]:
    """Returns a DataFrame, None if Yahoo has no data, or raises _RateLimited."""
    global _rl_until
    if time.time() < _rl_until:   # price-history limit only (quoteSummary is limited separately)
        raise _RateLimited()
    try:
        df = _ORIG_HISTORY(yf.Ticker(ticker), period=period, interval="1d",
                           auto_adjust=False, actions=True, raise_errors=True)
        return _clean(df)
    except Exception as e:  # rate limit, network, delisted
        if _is_rate_limit(e):
            with _rl_lock:
                if time.time() >= _rl_until:
                    logger.warning("Yahoo rate limit on price history — pausing fetches for 120s, serving stored data")
                _rl_until = time.time() + 120
            raise _RateLimited()
        logger.debug(f"daily fetch {ticker}: {e}")
        return None


def _merge_recent(ticker: str, recent: pd.DataFrame):
    with _lock:
        base = _daily.get(ticker)
        if base is None:
            _daily[ticker] = recent
        else:
            if recent.index.tz is not None and base.index.tz is not None and recent.index.tz != base.index.tz:
                recent = recent.tz_convert(base.index.tz)
            merged = pd.concat([base[~base.index.isin(recent.index)], recent]).sort_index()
            # keep only the store window (+ a little)
            cutoff = merged.index[-1] - pd.DateOffset(years=5, days=10)
            _daily[ticker] = merged[merged.index >= cutoff]
        _daily_ts[ticker] = time.time()


def _refresh(ticker: str):
    global _last_bg_call
    try:
        with _rl_lock:   # space out background refreshes
            wait = _last_bg_call + BG_MIN_INTERVAL - time.time()
            _last_bg_call = max(time.time(), _last_bg_call + BG_MIN_INTERVAL)
        if wait > 0:
            time.sleep(wait)
        recent = _fetch_daily(ticker, "5d")
        if recent is not None:
            _merge_recent(ticker, recent)
    except _RateLimited:
        with _lock:
            _daily_ts[ticker] = time.time() - _fresh_secs() + 120  # retry after back-off
    finally:
        with _lock:
            _refreshing.discard(ticker)


def _load(ticker: str) -> Optional[pd.DataFrame]:
    try:
        df = _fetch_daily(ticker)
    except _RateLimited:
        return None          # not "missing" — just try again later
    with _lock:
        if df is None:
            _missing[ticker] = time.time()
            return None
        _daily[ticker] = df
        _daily_ts[ticker] = time.time()
        _missing.pop(ticker, None)
        return df


# Old / malformed tickers that various modules build → valid Yahoo symbols
_TICKER_FIXES = {
    "ZOMATO.NS": "ETERNAL.NS", "TATAMOTORS.NS": "TMPV.NS", "LTIM.NS": "LTM.NS",
    "MAZAGON.NS": "MAZDOCK.NS", "NALCO.NS": "NATIONALUM.NS", "HPCL.NS": "HINDPETRO.NS",
    "MM.NS": "M&M.NS", "M%26M.NS": "M&M.NS",
    "NIFTY.NS": "^NSEI", "NIFTY50.NS": "^NSEI", "NIFTY 50.NS": "^NSEI",
    "BANKNIFTY.NS": "^NSEBANK", "NIFTYBANK.NS": "^NSEBANK", "SENSEX.NS": "^BSESN",
    "INDIAVIX.NS": "^INDIAVIX", "FINNIFTY.NS": "^CNXFIN",
}


def normalize(ticker: str) -> str:
    t = (ticker or "").strip()
    while t.upper().endswith(".NS.NS"):
        t = t[:-3]
    if t.startswith("^") and t.upper().endswith(".NS"):
        t = t[:-3]
    return _TICKER_FIXES.get(t.upper(), t)


def get_daily(ticker: str, block: bool = True) -> Optional[pd.DataFrame]:
    """Unadjusted daily bars for `ticker` (2y). Stale data is returned
    immediately while a background refresh runs."""
    ticker = normalize(ticker)
    with _lock:
        df = _daily.get(ticker)
        age = time.time() - _daily_ts.get(ticker, 0)
        miss_age = time.time() - _missing.get(ticker, 0)
    if df is not None:
        if age > _fresh_secs():
            with _lock:
                if ticker not in _refreshing:
                    _refreshing.add(ticker)
                    _pool.submit(_refresh, ticker)
        return df
    if ticker in _missing and miss_age < 15 * 60:
        return None
    return _load(ticker) if block else None


_deepening: set = set()


def _deepen(ticker: str):
    global _last_bg_call
    try:
        with _rl_lock:
            wait = _last_bg_call + BG_MIN_INTERVAL - time.time()
            _last_bg_call = max(time.time(), _last_bg_call + BG_MIN_INTERVAL)
        if wait > 0:
            time.sleep(wait)
        df = _fetch_daily(ticker, STORE_PERIOD)
        if df is not None:
            with _lock:
                _daily[ticker] = df
                _daily_ts[ticker] = time.time()
    except _RateLimited:
        pass
    finally:
        with _lock:
            _deepening.discard(ticker)


def _schedule_deepen(ticker: str):
    with _lock:
        if ticker in _deepening:
            return
        _deepening.add(ticker)
    _pool.submit(_deepen, ticker)


def deepen_short(min_years: float = 4.5) -> int:
    """Queue a full reload for stored tickers with < min_years of history."""
    with _lock:
        short = [t for t, df in _daily.items()
                 if len(df) and df.index[0] > df.index[-1] - pd.DateOffset(days=int(min_years * 365))]
    for t in short:
        _schedule_deepen(t)
    return len(short)


def warm(tickers: Iterable[str], workers: int = 8) -> int:
    """Bulk-load daily history for many tickers in parallel. Returns count loaded."""
    todo = [t for t in dict.fromkeys(normalize(x) for x in tickers) if t not in _daily]
    if not todo:
        return 0
    t0 = time.time()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(_load, todo))
    ok = sum(r is not None for r in res)
    logger.info(f"yahoo_store warmed {ok}/{len(todo)} tickers in {time.time() - t0:.1f}s")
    return ok


def refresh_all(tickers: Optional[Iterable[str]] = None, workers: int = 6) -> int:
    """Refresh the last few daily bars for loaded tickers (used by a background loop)."""
    with _lock:
        todo = list(tickers) if tickers is not None else list(_daily.keys())
    def safe(t):
        try:
            return _fetch_daily(t, "5d")
        except _RateLimited:
            return None
    with ThreadPoolExecutor(max_workers=workers) as ex:
        res = list(ex.map(safe, todo))
    n = 0
    for t, df in zip(todo, res):
        if df is not None:
            _merge_recent(t, df)
            n += 1
    return n


def loaded_count() -> int:
    return len(_daily)


_SNAPSHOT = None


def _snapshot_path() -> str:
    import os
    d = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".cache")
    os.makedirs(d, exist_ok=True)
    return os.path.join(d, "daily_store.pkl")


def save_snapshot() -> int:
    """Persist the daily store so restarts don't re-download everything."""
    import pickle, os
    with _lock:
        snap = {"daily": dict(_daily), "ts": dict(_daily_ts)}
    tmp = _snapshot_path() + ".tmp"
    with open(tmp, "wb") as f:
        pickle.dump(snap, f, protocol=pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, _snapshot_path())
    return len(snap["daily"])


def load_snapshot(max_age_days: float = 5) -> int:
    import pickle, os
    p = _snapshot_path()
    if not os.path.exists(p) or time.time() - os.path.getmtime(p) > max_age_days * 86400:
        return 0
    try:
        with open(p, "rb") as f:
            snap = pickle.load(f)
        with _lock:
            for t, df in snap.get("daily", {}).items():
                if t not in _daily:
                    _daily[t] = df
                    _daily_ts[t] = snap.get("ts", {}).get(t, 0)
        logger.info(f"yahoo_store loaded {len(snap.get('daily', {}))} tickers from disk snapshot")
        return len(snap.get("daily", {}))
    except Exception as e:
        logger.warning(f"snapshot load failed: {e}")
        return 0


# ──────────────────────────────────────────────────────────────────
# Slicing helpers
# ──────────────────────────────────────────────────────────────────

def slice_period(df: pd.DataFrame, period: str) -> pd.DataFrame:
    if period in _ROWS_FOR_PERIOD:
        return df.iloc[-_ROWS_FOR_PERIOD[period]:]
    off = _PERIOD_OFFSETS.get(period)
    if off is None:
        return df
    start = df.index[-1] - off
    return df[df.index > start]


_RESAMPLE = {"1wk": "W-MON", "1mo": "MS"}


def resample(df: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Daily → weekly/monthly bars (Yahoo-style: weeks start Monday, months on the 1st)."""
    rule = _RESAMPLE[interval]
    agg = {"Open": "first", "High": "max", "Low": "min", "Close": "last", "Volume": "sum"}
    for c, how in (("Adj Close", "last"), ("Dividends", "sum"), ("Stock Splits", "max"), ("Capital Gains", "sum")):
        if c in df:
            agg[c] = how
    out = df.resample(rule, label="left", closed="left").agg(agg)
    return out[out["Close"].notna()]


def covers(df: pd.DataFrame, period: str) -> bool:
    """Does the stored history reach back far enough for `period`?"""
    if period not in ("5y",):
        return True
    return df.index[0] <= df.index[-1] - pd.DateOffset(years=5) + pd.DateOffset(days=20)


def _adjusted(df: pd.DataFrame) -> pd.DataFrame:
    out = df.copy()
    if "Adj Close" in out:
        ratio = (out["Adj Close"] / out["Close"]).replace([np.inf, -np.inf], np.nan).fillna(1.0)
        for c in ("Open", "High", "Low"):
            out[c] = out[c] * ratio
        out["Close"] = out["Adj Close"]
        out = out.drop(columns=["Adj Close"])
    return out


# ──────────────────────────────────────────────────────────────────
# yfinance.Ticker.history patch
# ──────────────────────────────────────────────────────────────────

def _patched_history(self, period=None, interval="1d", start=None, end=None,
                     prepost=False, actions=True, auto_adjust=True, back_adjust=False,
                     repair=False, keepna=False, proxy=None, rounding=False,
                     timeout=10, raise_errors=False):
    ticker = getattr(self, "ticker", None)
    if ticker and normalize(ticker) != ticker:
        self.ticker = ticker = normalize(ticker)
    if period is None and start is None and end is None:
        period = "1mo"
    if (ticker and start is None and end is None and interval in ("1d", "1wk", "1mo")
            and period in _PERIOD_OFFSETS and not back_adjust and not repair and not prepost):
        df = get_daily(ticker)
        if df is None:
            return pd.DataFrame()
        if not covers(df, period):
            _schedule_deepen(ticker)
        out = slice_period(df, period)
        if interval != "1d":
            out = resample(out, interval)
        out = _adjusted(out) if auto_adjust else out.copy()
        if not actions:
            out = out.drop(columns=[c for c in ("Dividends", "Stock Splits", "Capital Gains") if c in out])
        if rounding:
            out = out.round(2)
        return out
    # Everything else: original call, with a short-lived cache.
    key = (ticker, period, interval, str(start), str(end), prepost, actions, auto_adjust, back_adjust)
    ttl = PASSTHROUGH_TTL_INTRADAY if interval[-1] in "mh" else PASSTHROUGH_TTL
    hit = _pt_cache.get(key)
    if hit and time.time() - hit[0] < ttl:
        return hit[1].copy()
    df = _ORIG_HISTORY(self, period=period, interval=interval, start=start, end=end,
                       prepost=prepost, actions=actions, auto_adjust=auto_adjust,
                       back_adjust=back_adjust, repair=repair, keepna=keepna,
                       rounding=rounding, timeout=timeout, raise_errors=raise_errors)
    if df is not None and not df.empty:
        _pt_cache[key] = (time.time(), df)
        if len(_pt_cache) > 2000:
            for k in list(_pt_cache)[:500]:
                _pt_cache.pop(k, None)
    return df


def install_history_patch():
    install_json_cache()
    if yf.Ticker.history is not _patched_history:
        yf.Ticker.history = _patched_history
        logger.info("yfinance.Ticker.history patched to use shared daily store")


# ──────────────────────────────────────────────────────────────────
# Yahoo chart-API compatible payloads
# ──────────────────────────────────────────────────────────────────

_INTERVALS_FROM_STORE = {"1d"}


def _f(v):
    try:
        v = float(v)
        return None if (np.isnan(v) or np.isinf(v)) else v
    except Exception:
        return None


def chart_payload(ticker: str, range_: str = "1y", interval: str = "1d") -> Optional[Dict]:
    """Build a dict shaped like Yahoo's /v8/finance/chart `result[0]`."""
    ticker = normalize(ticker)
    full = get_daily(ticker)
    if interval in ("1d", "1wk", "1mo") and range_ in _PERIOD_OFFSETS and full is not None:
        if not covers(full, range_):
            _schedule_deepen(ticker)
        df = slice_period(full, range_)
        if interval != "1d":
            df = resample(df, interval)
    elif interval in _INTERVALS_FROM_STORE and range_ in _PERIOD_OFFSETS:
        return None
    else:
        try:
            df = yf.Ticker(ticker).history(period=range_, interval=interval, auto_adjust=False, actions=False)
        except Exception as e:
            logger.debug(f"chart passthrough {ticker} {range_} {interval}: {e}")
            df = None
        if df is None or df.empty:
            return None
    if df.empty:
        return None

    last = df.iloc[-1]
    daily = full if full is not None else df
    prev_close = float(daily["Close"].iloc[-2]) if len(daily) > 1 else float(daily["Close"].iloc[-1])
    yr = daily.iloc[-252:]
    meta = {
        "symbol": ticker,
        "currency": "INR" if ticker.endswith((".NS", ".BO")) or ticker.startswith("^NSE") or ticker in ("^BSESN", "^INDIAVIX", "^CNXIT") else "",
        "exchangeName": "NSE" if ticker.endswith(".NS") else "",
        "regularMarketPrice": float(daily["Close"].iloc[-1]),
        # NOTE: callers treat this as the previous *day's* close.
        "chartPreviousClose": prev_close,
        "previousClose": prev_close,
        "regularMarketOpen": _f(daily["Open"].iloc[-1]),
        "regularMarketDayHigh": _f(daily["High"].iloc[-1]),
        "regularMarketDayLow": _f(daily["Low"].iloc[-1]),
        "regularMarketVolume": int(daily["Volume"].iloc[-1] or 0),
        "fiftyTwoWeekHigh": _f(yr["High"].max()),
        "fiftyTwoWeekLow": _f(yr["Low"].min()),
        "regularMarketTime": int(daily.index[-1].timestamp()),
        "dataGranularity": interval,
        "range": range_,
    }
    q = {
        "open": [_f(v) for v in df["Open"]],
        "high": [_f(v) for v in df["High"]],
        "low": [_f(v) for v in df["Low"]],
        "close": [_f(v) for v in df["Close"]],
        "volume": [int(v) if v == v else 0 for v in df["Volume"]],
    }
    ind = {"quote": [q]}
    if "Adj Close" in df:
        ind["adjclose"] = [{"adjclose": [_f(v) for v in df["Adj Close"]]}]
    return {"meta": meta, "timestamp": [int(ts.timestamp()) for ts in df.index], "indicators": ind}


# ──────────────────────────────────────────────────────────────────
# requests.Session drop-in
# ──────────────────────────────────────────────────────────────────

class _Resp:
    def __init__(self, status: int, payload: Any = None, text: str = ""):
        self.status_code = status
        self._payload = payload
        self.text = text if text else ("" if payload is None else "{}")
        self.ok = 200 <= status < 300

    def json(self):
        if self._payload is None:
            raise ValueError("no JSON")
        return self._payload

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(f"HTTP {self.status_code}")


_CHART_RE = re.compile(r"/v8/finance/chart/([^/?]+)")


class YahooSession:
    """Looks enough like requests.Session for this codebase's Yahoo calls."""

    def __init__(self):
        self.headers: Dict[str, str] = {}
        self.verify = False
        self._plain = requests.Session()

    def get(self, url: str, params: Optional[Dict] = None, timeout: float = 20, **kw):
        params = dict(params or {})
        url = url.replace("/v11/finance/quoteSummary/", "/v10/finance/quoteSummary/")
        u = urlparse(url)
        for k, v in parse_qs(u.query).items():
            params.setdefault(k, v[0])
        if "yahoo.com" not in u.netloc:
            return self._plain.get(url, params=params, timeout=timeout, **kw)
        m = _CHART_RE.search(u.path)
        if m:
            sym = unquote(m.group(1))
            payload = chart_payload(sym, params.get("range", "1mo"), params.get("interval", "1d"))
            if payload is None:
                return _Resp(404, {"chart": {"result": None, "error": {"code": "Not Found"}}})
            return _Resp(200, {"chart": {"result": [payload], "error": None}})
        # quoteSummary and other Yahoo JSON APIs: go through yfinance's fetcher
        # (handles Yahoo's cookie/crumb requirements the way Ticker.info does).
        try:
            from yfinance.data import YfData
            params.pop("crumb", None)
            data = YfData().get_raw_json(url.split("?")[0], params=params, timeout=timeout)
            return _Resp(200, data)
        except Exception as e:
            logger.debug(f"YahooSession passthrough {url}: {e}")
            return _Resp(502, None, str(e))

    def close(self):
        pass

    def mount(self, *a, **k):
        pass


# ──────────────────────────────────────────────────────────────────
# Persistent cache for Yahoo JSON APIs (quoteSummary / v7 quote / …)
# ──────────────────────────────────────────────────────────────────
# Ticker.info, analyst ratings, earnings, holders etc. all go through
# yfinance's YfData.get_raw_json. Yahoo rate-limits these aggressively, so we
# cache responses on disk (survives restarts) and serve the last good copy
# while rate-limited.

import json as _json
import os as _os
import sqlite3 as _sqlite3
from urllib.parse import urlencode as _urlencode

_JSON_DB_PATH = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), ".cache", "yahoo_json.sqlite")
_json_db = None
_json_lock = threading.Lock()
_rate_limited_until = 0.0
_ORIG_RAW_JSON = None


def _db():
    global _json_db
    if _json_db is None:
        _os.makedirs(_os.path.dirname(_JSON_DB_PATH), exist_ok=True)
        _json_db = _sqlite3.connect(_JSON_DB_PATH, check_same_thread=False)
        _json_db.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, ts REAL, body TEXT)")
    return _json_db


def _json_ttl(url: str) -> float:
    if "/v7/finance/quote" in url or "/finance/chart" in url:
        return 60
    if "getcrumb" in url:
        return 0
    return 6 * 3600   # quoteSummary, fundamentals-timeseries, search, …


def _cached_raw_json(self, url, params=None, timeout=30):
    global _rate_limited_until
    ttl = _json_ttl(url)
    if ttl <= 0:
        return _ORIG_RAW_JSON(self, url, params=params, timeout=timeout)
    p = {k: v for k, v in (params or {}).items() if k != "crumb"}
    key = url + "?" + _urlencode(sorted((k, str(v)) for k, v in p.items()))
    with _json_lock:
        row = _db().execute("SELECT ts, body FROM kv WHERE k=?", (key,)).fetchone()
    if row and time.time() - row[0] < ttl:
        return _json.loads(row[1])
    if time.time() < _rate_limited_until:
        if row:
            return _json.loads(row[1])
        from yfinance.exceptions import YFRateLimitError
        raise YFRateLimitError()
    try:
        data = _ORIG_RAW_JSON(self, url, params=params, timeout=timeout)
    except Exception as e:
        if "Rate" in type(e).__name__ or "429" in str(e) or "Too Many" in str(e):
            _rate_limited_until = time.time() + 120
            logger.warning("Yahoo rate limit hit — serving cached data for 120s")
        if row:
            return _json.loads(row[1])
        raise
    with _json_lock:
        _db().execute("INSERT OR REPLACE INTO kv VALUES (?,?,?)", (key, time.time(), _json.dumps(data)))
        _db().commit()
    return data


def install_json_cache():
    global _ORIG_RAW_JSON
    from yfinance.data import YfData
    if _ORIG_RAW_JSON is None:
        _ORIG_RAW_JSON = YfData.get_raw_json
        YfData.get_raw_json = _cached_raw_json
        logger.info(f"Yahoo JSON cache enabled at {_JSON_DB_PATH}")


def rate_limited() -> bool:
    return time.time() < max(_rate_limited_until, _rl_until)
