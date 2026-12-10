"""
Stale-while-revalidate response cache for GET /api/* endpoints.

* Fresh hit  (age < ttl)            → served from memory instantly.
* Stale hit  (ttl ≤ age < max_stale) → served from memory instantly, and one
  background request refreshes the entry.
* Miss                               → computed normally, then stored.

Only 200 responses without an "error" key are cached; streams, websockets and
non-GET requests are never cached. Add `?nocache=1` (or header
`x-cache-bypass: 1`) to force a live computation.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Dict, List, Optional, Tuple

import aiohttp
from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger("response_cache")

# (path prefix, ttl seconds) — first match wins
TTL_RULES: List[Tuple[str, int]] = [
    ("/api/stream", 0), ("/ws", 0), ("/health", 0), ("/api/health", 0),
    ("/api/portfolio", 0), ("/api/system", 0), ("/api/timesfm/status", 0),
    # live-ish market data
    ("/api/quote/", 10), ("/api/price/", 10), ("/api/indices", 10), ("/api/market/", 15),
    ("/api/snapshot", 5), ("/api/macro", 30), ("/api/screener/gainers", 15),
    ("/api/screener/losers", 15), ("/api/screener/nifty50", 15), ("/api/screener/psu", 15),
    ("/api/sectors", 30), ("/api/sector/spotlight", 30), ("/api/breadth", 30),
    ("/api/fear-greed", 30), ("/api/heatmap", 30), ("/api/history/", 30),
    # slow-moving / expensive
    ("/api/fundamental", 3600), ("/api/fundamentals", 3600), ("/api/screener/advanced", 1800),
    ("/api/screener/magic-formula", 1800), ("/api/calendar", 1800), ("/api/alternative", 900),
    ("/api/institutional", 3600), ("/api/mf-intelligence", 3600), ("/api/earnings", 1800),
    ("/api/dividend-analysis", 3600), ("/api/events", 3600), ("/api/event-analysis", 3600),
    ("/api/timesfm", 900), ("/api/geo-news", 600), ("/api/news", 300),
    ("/api/recommend", 300), ("/api/recommendations", 300), ("/api/global-macro", 120),
    ("/api/yield-curve", 300), ("/api/cross-correlation", 900), ("/api/macro-regime", 300),
    ("/api/cross-asset-momentum", 300), ("/api/india-macro-sensitivity", 900),
    ("/api/shipping", 300), ("/api/geopolitical-risk", 600), ("/api/repeating-patterns", 900),
    ("/api/sector-rotation", 300), ("/api/factor-model", 900), ("/api/risk", 300),
    ("/api/backtest", 900), ("/api/vol-surface", 60),
]
DEFAULT_TTL = 60
MAX_STALE = 24 * 3600
MAX_ENTRIES = 3000

_cache: Dict[str, Tuple[float, int, List[Tuple[bytes, bytes]], bytes]] = {}
_refreshing: set = set()
_self_base: Optional[str] = None


def ttl_for(path: str) -> int:
    for prefix, ttl in TTL_RULES:
        if path.startswith(prefix):
            return ttl
    return DEFAULT_TTL if path.startswith("/api/") else 0


def _cacheable_body(body: bytes) -> bool:
    if len(body) < 2:
        return False
    head = body[:4000]
    try:
        obj = json.loads(body) if len(body) < 2_000_000 else None
    except Exception:
        return False
    if isinstance(obj, dict) and obj.get("error"):
        return False
    if obj in ([], {}, None) and b'"error"' not in head:
        return False
    return True


class ResponseCacheMiddleware:
    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        global _self_base
        if scope["type"] != "http" or scope.get("method") != "GET":
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        ttl = ttl_for(path)
        qs = scope.get("query_string", b"").decode()
        headers = dict(scope.get("headers") or [])
        bypass = "nocache=1" in qs or headers.get(b"x-cache-bypass") == b"1"
        if ttl <= 0:
            return await self.app(scope, receive, send)
        if _self_base is None and scope.get("server"):
            host, port = scope["server"]
            _self_base = f"http://127.0.0.1:{port}"

        key = path + ("?" + "&".join(p for p in qs.split("&") if p and p != "nocache=1") if qs else "")
        now = time.time()
        hit = _cache.get(key)
        if hit and not bypass:
            ts, status, hdrs, body = hit
            age = now - ts
            if age < min(MAX_STALE, max(300, ttl * 20)):
                if age >= ttl and key not in _refreshing:
                    _refreshing.add(key)
                    asyncio.create_task(_revalidate(key))
                await send({"type": "http.response.start", "status": status,
                            "headers": hdrs + [(b"x-cache", b"HIT" if age < ttl else b"STALE"),
                                               (b"x-cache-age", str(int(age)).encode())]})
                await send({"type": "http.response.body", "body": body})
                return

        # Miss / bypass → run the app and capture the response
        start: Dict = {}
        chunks: List[bytes] = []

        async def capture(message: Message):
            if message["type"] == "http.response.start":
                start.update(message)
                return
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body = b"".join(chunks)
                status = start.get("status", 200)
                hdrs = [(k, v) for k, v in start.get("headers", []) if k.lower() not in (b"content-length",)]
                hdrs.append((b"content-length", str(len(body)).encode()))
                if status == 200 and _cacheable_body(body):
                    _cache[key] = (time.time(), status, hdrs, body)
                    if len(_cache) > MAX_ENTRIES:
                        for k in sorted(_cache, key=lambda k: _cache[k][0])[:500]:
                            _cache.pop(k, None)
                await send({"type": "http.response.start", "status": status,
                            "headers": hdrs + [(b"x-cache", b"MISS")]})
                await send({"type": "http.response.body", "body": body})
                return
            await send(message)

        await self.app(scope, receive, capture)


async def _revalidate(key: str):
    try:
        if not _self_base:
            return
        timeout = aiohttp.ClientTimeout(total=180)
        async with aiohttp.ClientSession(timeout=timeout) as s:
            async with s.get(_self_base + key, headers={"x-cache-bypass": "1"}) as r:
                await r.read()  # the middleware stores the fresh response
    except Exception as e:
        logger.debug(f"revalidate {key}: {e}")
    finally:
        _refreshing.discard(key)


async def prewarm(base: str, paths: List[str], concurrency: int = 4):
    """Request `paths` once so the first real page load is a cache hit."""
    global _self_base
    _self_base = _self_base or base
    sem = asyncio.Semaphore(concurrency)
    t0 = time.time()
    ok = 0

    async def one(s: aiohttp.ClientSession, p: str):
        nonlocal ok
        async with sem:
            try:
                async with s.get(base + p, headers={"x-cache-bypass": "1"}) as r:
                    await r.read()
                    ok += r.status == 200
            except Exception as e:
                logger.debug(f"prewarm {p}: {e}")

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=240)) as s:
        await asyncio.gather(*(one(s, p) for p in paths))
    logger.info(f"Prewarmed {ok}/{len(paths)} endpoints in {time.time() - t0:.1f}s")


def stats() -> Dict:
    return {"entries": len(_cache), "refreshing": len(_refreshing)}
