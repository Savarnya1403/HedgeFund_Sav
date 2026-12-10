"""
Shared NSE availability gate.

nseindia.com blocks automated clients (HTTP 401/403, redirects, timeouts).
Without a gate, every NSE-backed endpoint waited 10–45s on timeouts/retries
before falling back. This module:

  * tracks NSE availability process-wide (one breaker for every module);
  * patches `requests.Session.request` so calls to nseindia.com fail
    instantly while NSE is known to be blocking, use a short timeout, and
    trip the breaker on 401/403/redirect-to-block responses.
"""
from __future__ import annotations

import logging
import threading
import time

import requests

logger = logging.getLogger("nse_gate")

COOLDOWN = 600          # seconds to fail fast after NSE blocks us
NSE_TIMEOUT = 5         # cap per-request timeout for NSE

_blocked_until = 0.0
_lock = threading.Lock()


def available() -> bool:
    return time.time() >= _blocked_until


def trip(why: str):
    global _blocked_until
    with _lock:
        if time.time() >= _blocked_until:
            logger.warning(f"NSE unavailable ({why}) — failing fast for {COOLDOWN}s")
        _blocked_until = time.time() + COOLDOWN


def status() -> dict:
    return {"available": available(), "retry_in_s": max(0, int(_blocked_until - time.time()))}


_orig_request = requests.Session.request


def _gated_request(self, method, url, *args, **kwargs):
    if "nseindia.com" not in str(url):
        return _orig_request(self, method, url, *args, **kwargs)
    if not available():
        raise requests.ConnectionError("NSE unavailable (circuit open)")
    t = kwargs.get("timeout")
    kwargs["timeout"] = NSE_TIMEOUT if t is None else min(float(t) if not isinstance(t, tuple) else NSE_TIMEOUT, NSE_TIMEOUT)
    try:
        r = _orig_request(self, method, url, *args, **kwargs)
    except (requests.Timeout, requests.ConnectionError) as e:
        trip(type(e).__name__)
        raise
    if r.status_code in (401, 403):
        trip(f"HTTP {r.status_code}")
    return r


def install():
    if requests.Session.request is not _gated_request:
        requests.Session.request = _gated_request
