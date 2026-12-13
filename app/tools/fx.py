"""Currency conversion for prices read off web pages, so every sum in a plan is worked out in one currency.

Live rates come from Frankfurter (open source, no key), which serves the European Central Bank's daily reference
rates for about 30 currencies, rupees included. They are kept in memory for 12 hours: a server that has gone idle
fetches them again on its next plan. A currency the bank doesn't publish (dirhams, Sri Lankan or Nepali rupees),
or a moment when Frankfurter can't be reached, falls back to a fixed table in this file, and the result is marked
as approximate so the plan says so."""

from __future__ import annotations

import asyncio
import os
import re
import time
from dataclasses import dataclass

import httpx

URL = os.getenv("FX_URL", "https://api.frankfurter.dev/v1/latest")
CACHE_SECONDS = 12 * 3600
TIMEOUT = float(os.getenv("FX_TIMEOUT_SECONDS", "4") or 4)

# units of each currency per US dollar: rounded typical rates, used only when no live rate is at hand
TABLE = {"USD": 1.0, "INR": 85.0, "EUR": 0.92, "GBP": 0.79, "MYR": 4.4, "THB": 34.0, "SGD": 1.33,
         "AED": 3.67, "JPY": 150.0, "AUD": 1.52, "CAD": 1.37, "IDR": 16000.0, "LKR": 300.0, "NPR": 136.0,
         "CHF": 0.88, "CNY": 7.2, "HKD": 7.8, "NZD": 1.68, "PHP": 57.0, "KRW": 1380.0, "VND": 25000.0,
         "QAR": 3.64, "SAR": 3.75, "TRY": 34.0, "ZAR": 18.0, "BDT": 120.0, "MVR": 15.4, "BTN": 85.0}

_live: dict[str, float] = {}          # units of each currency per US dollar, from the last good fetch
_state = {"at": 0.0, "date": "", "tried": 0.0}
_lock = asyncio.Lock()


@dataclass
class Converted:
    amount: float
    live: bool           # False: a fixed table rate, so the figure is approximate
    note: str            # where the rate came from, for the plan and the trace


def _fresh() -> bool:
    return bool(_live) and time.time() - _state["at"] < CACHE_SECONDS


async def ensure(http: httpx.AsyncClient | None) -> bool:
    """Fetch today's rates once per 12 hours. Never raises: on any failure the table is used instead, and the
    fetch is not tried again for a minute so a down service doesn't slow every plan."""
    if _fresh() or http is None:
        return _fresh()
    async with _lock:
        if _fresh() or time.time() - _state["tried"] < 60:
            return _fresh()
        _state["tried"] = time.time()
        try:
            r = await http.get(URL, params={"base": "USD"}, timeout=TIMEOUT)
            r.raise_for_status()
            body = r.json()
            rates = {k.upper(): float(v) for k, v in (body.get("rates") or {}).items()
                     if isinstance(v, (int, float)) and v > 0}
            if "INR" not in rates:
                return False
            rates["USD"] = 1.0
            _live.clear()
            _live.update(rates)
            _state["at"], _state["date"] = time.time(), str(body.get("date") or "")[:10]
            return True
        except (httpx.HTTPError, ValueError, TypeError, AttributeError):
            return False


def _per_usd(code: str) -> tuple[float | None, bool]:
    if code in _live and _fresh():
        return _live[code], True
    return TABLE.get(code), False


def convert(amount: float, frm: str, to: str = "INR") -> Converted | None:
    """amount in frm, expressed in to. None for a currency neither the live rates nor the table know."""
    frm, to = (frm or "").upper().strip(), (to or "").upper().strip()
    if frm == to:
        return Converted(float(amount), True, "")
    a, live_a = _per_usd(frm)
    b, live_b = _per_usd(to)
    if not a or not b:
        return None
    live = live_a and live_b
    note = (f"European Central Bank rate of {_state['date']} via Frankfurter" if live
            else "a typical rate (no live rate for this currency right now)")
    return Converted(float(amount) / a * b, live, note)


def rate(frm: str, to: str = "INR") -> float | None:
    out = convert(1.0, frm, to)
    return out.amount if out else None


def note(frm: str, to: str = "INR") -> str:
    """Where the rate between two currencies comes from, in words for the plan."""
    out = convert(1.0, frm, to)
    return out.note if out and out.note else "a typical rate"


def status() -> dict:
    """For the trace: whether live rates are loaded, from which day, and how many currencies."""
    return {"live": _fresh(), "date": _state["date"], "currencies": len(_live)}


# ---------- prices written in page text ----------
# "$27", "US$ 1,200", "€45", "RM 120", "฿900", "27 USD", "120 MYR". Rupee prices are left alone.
_SIGN = {"$": "USD", "us$": "USD", "€": "EUR", "£": "GBP", "rm": "MYR", "฿": "THB", "s$": "SGD", "¥": "JPY",
         "a$": "AUD", "c$": "CAD", "aed": "AED", "dhs": "AED"}
_CODES = "USD|EUR|GBP|MYR|THB|SGD|AED|JPY|AUD|CAD|IDR|LKR|NPR|CHF|CNY|HKD|NZD|PHP|VND|QAR|SAR|BDT|MVR"
_BEFORE = re.compile(r"(?<![A-Za-z₹])(US\$|S\$|A\$|C\$|\$|€|£|฿|¥|RM|AED|Dhs)\s?(\d+(?:,\d{3})*(?:\.\d+)?)", re.I)
_AFTER = re.compile(rf"(?<![\w.])(\d+(?:,\d{3})*(?:\.\d+)?)\s?({_CODES})\b")


def annotate(text: str, to: str = "INR", limit: int = 6) -> str:
    """Page text with a converted figure after each foreign price: "$27" becomes "$27 (about ₹2,295)"."""
    if not text or to.upper() != "INR":
        return text
    done = 0

    def sub(amount_txt: str, code: str, whole: str) -> str:
        nonlocal done
        if done >= limit:
            return whole
        try:
            amount = float(amount_txt.replace(",", ""))
        except ValueError:
            return whole
        out = convert(amount, code, to)
        if not out or amount <= 0:
            return whole
        done += 1
        return f"{whole} (about ₹{out.amount:,.0f})"

    text = _BEFORE.sub(lambda m: sub(m.group(2), _SIGN.get(m.group(1).lower(), "USD"), m.group(0)), text)
    return _AFTER.sub(lambda m: sub(m.group(1), m.group(2).upper(), m.group(0)), text)


def has_foreign(text: str) -> bool:
    return bool(text and (_BEFORE.search(text) or _AFTER.search(text)))
