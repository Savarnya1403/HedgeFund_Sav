"""
Theoretical (model) option chain — used when NSE's live option chain is not
reachable. Everything here is *computed*, not observed:

  * expiries follow NSE's schedule (NIFTY weekly on Tuesdays; monthly = last
    Tuesday of the month; stock options monthly only);
  * IV per strike/expiry comes from the same parametric smile used by the
    vol-surface page, anchored to a live ATM vol (India VIX for NIFTY);
  * prices and Greeks are Black-Scholes on that IV.

Open interest, volume, PCR and max-pain need real market positioning data and
are therefore returned as null.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta
from math import log, sqrt
from typing import Dict, List

import vol_surface as _vs

RISK_FREE = 0.065
_INDEX_STEPS = {"NIFTY": 50, "NIFTY 50": 50, "BANKNIFTY": 100, "NIFTY BANK": 100, "FINNIFTY": 50}


def _last_tuesday(y: int, m: int) -> date:
    nxt = date(y + (m == 12), m % 12 + 1, 1)
    d = nxt - timedelta(days=1)
    while d.weekday() != 1:
        d -= timedelta(days=1)
    return d


def expiries(symbol: str, today: date | None = None) -> List[date]:
    today = today or date.today()
    out = set()
    y, m = today.year, today.month
    for _ in range(4):
        lt = _last_tuesday(y, m)
        if lt >= today:
            out.add(lt)
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    if symbol.upper() in ("NIFTY", "NIFTY 50"):
        d = today + timedelta(days=(1 - today.weekday()) % 7)
        for _ in range(3):
            out.add(d)
            d += timedelta(days=7)
    return sorted(out)[:5]


def strike_step(symbol: str, spot: float) -> float:
    if symbol.upper() in _INDEX_STEPS:
        return _INDEX_STEPS[symbol.upper()]
    for lim, step in ((100, 1), (250, 2.5), (500, 5), (1000, 10), (2500, 20), (5000, 50), (10000, 100)):
        if spot < lim:
            return step
    return 250


def smile_iv(atm_iv: float, m: float, T: float) -> float:
    """Same parametric smile as vol_surface.build_vol_surface, continuous in T."""
    base = atm_iv + max(-0.02, min(0.03, 0.025 - 0.14 * (T - 1 / 12)))
    lm = log(m)
    skew = -0.18 * lm * (1 - min(T, 1.0) * 0.5)
    return max(0.05, min(2.0, base + skew + 0.90 * lm * lm))


def build_chain(symbol: str, spot: float, atm_iv: float, iv_rank: Dict | None = None,
                n_strikes: int = 20) -> Dict:
    sym = symbol.upper()
    step = strike_step(sym, spot)
    atm = round(spot / step) * step
    strikes = [atm + i * step for i in range(-n_strikes, n_strikes + 1) if atm + i * step > 0]
    now = datetime.now()
    exps = expiries(sym)
    chain: Dict[str, Dict] = {}
    surface: Dict[str, Dict] = {}
    exp_labels = []
    for e in exps:
        label = e.strftime("%d-%b-%Y")
        exp_labels.append(label)
        T = max((datetime.combine(e, datetime.min.time()) + timedelta(hours=15, minutes=30) - now).total_seconds()
                / (365 * 86400), 1 / 365 / 24)
        rows = {}
        for k in strikes:
            iv = smile_iv(atm_iv, k / spot, T)
            row = {}
            for side, typ in (("CE", "call"), ("PE", "put")):
                row[side] = {
                    "ltp": round(_vs.bs_price(spot, k, T, iv, typ, RISK_FREE), 2),
                    "iv": round(iv * 100, 2),
                    "oi": None, "change_oi": None, "volume": None,
                    "greeks": _vs.bs_greeks(spot, k, T, iv, typ, RISK_FREE),
                }
            rows[str(int(k) if float(k).is_integer() else k)] = row
            surface.setdefault(str(int(k) if float(k).is_integer() else k), {})[label] = round(iv * 100, 2)
        chain[label] = rows

    T_near = max((datetime.combine(exps[0], datetime.min.time()) - now).total_seconds() / (365 * 86400), 1 / 365)
    near_atm = smile_iv(atm_iv, 1.0, T_near)
    # 25-delta wings ≈ ±0.675σ√T in log-moneyness
    w = 0.675 * near_atm * sqrt(T_near)
    put25, call25 = smile_iv(atm_iv, pow(2.718281828, -w), T_near), smile_iv(atm_iv, pow(2.718281828, w), T_near)
    far_T = max((datetime.combine(exps[-1], datetime.min.time()) - now).total_seconds() / (365 * 86400), T_near)
    return {
        "symbol": sym,
        "underlying_price": round(spot, 2),
        "expiries": exp_labels,
        "chain": chain,
        "atm_iv": round(near_atm * 100, 2),
        "expected_move_pct": round(near_atm * sqrt(T_near) * 100, 2),
        "pcr": None,
        "max_pain": None,
        "iv_surface": surface,
        "iv_rank": iv_rank or {},
        "skew": {
            "skew_25d": round((put25 - call25) * 100, 2),
            "risk_reversal": round((call25 - put25) * 100, 2),
            "butterfly": round(((put25 + call25) / 2 - near_atm) * 100, 2),
            "term_structure_slope": round((smile_iv(atm_iv, 1.0, far_T) - near_atm) * 100, 2),
        },
        "oi_analysis": None,
        "data_source": "model",
        "notice": ("Theoretical chain: NSE's live option chain is not reachable from this server, so prices, "
                   "IVs and Greeks are Black-Scholes values on a parametric smile anchored to live ATM vol. "
                   "Open interest, volume, PCR and max pain require live NSE data and are not shown."),
        "timestamp": now.isoformat(),
    }
