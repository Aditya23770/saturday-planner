"""Per-IP limits: questions per minute and per day.

On Vercel each serverless instance has its own memory and forgets it on a cold start, so an
in-memory counter alone can be beaten by spreading requests across instances. When a Redis REST
store is configured (Upstash, which Vercel's marketplace sets up as KV_REST_API_URL and
KV_REST_API_TOKEN), every instance counts in the same place. Without one, or if the store does not
answer quickly, the in-memory counter still applies, so the app never goes down because of the limiter.

IPs are hashed before they are used as keys, so the store never holds a raw address.
"""

import hashlib
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import httpx

DAY_TZ = timezone(timedelta(minutes=330))  # the daily count resets at midnight India time
_memory: dict[str, tuple[float, int]] = defaultdict(lambda: (0.0, 0))


def _store() -> tuple[str, str] | None:
    url = os.getenv("UPSTASH_REDIS_REST_URL") or os.getenv("KV_REST_API_URL") or ""
    token = os.getenv("UPSTASH_REDIS_REST_TOKEN") or os.getenv("KV_REST_API_TOKEN") or ""
    return (url.rstrip("/"), token) if url.startswith("https://") and token else None


def _keys(ip: str, now: float) -> tuple[str, str]:
    who = hashlib.sha256(f"saunter:{ip}".encode()).hexdigest()[:20]
    day = datetime.fromtimestamp(now, DAY_TZ).strftime("%Y%m%d")
    return f"rl:m:{who}:{int(now // 60)}", f"rl:d:{who}:{day}"


def _memory_incr(key: str, ttl: int, now: float) -> int:
    expires, count = _memory[key]
    if expires < now:
        count = 0
    _memory[key] = (now + ttl, count + 1)
    if len(_memory) > 50_000:  # drop old windows so a long-lived instance stays small
        for k in [k for k, (e, _) in _memory.items() if e < now]:
            _memory.pop(k, None)
    return count + 1


async def _incr(key: str, ttl: int, now: float, http: httpx.AsyncClient | None) -> int:
    store = _store()
    if store and http is not None:
        url, token = store
        try:
            r = await http.post(f"{url}/pipeline", headers={"Authorization": f"Bearer {token}"},
                                json=[["INCR", key], ["EXPIRE", key, str(ttl), "NX"]], timeout=1.5)
            r.raise_for_status()
            return int(r.json()[0]["result"])
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError):
            pass  # fall back to this instance's own count
    return _memory_incr(key, ttl, now)


async def check(ip: str, per_minute: int, per_day: int, http: httpx.AsyncClient | None = None) -> str | None:
    """Count one question. Returns None when allowed, else "minute" or "day".

    A question refused for the minute limit does not use up the daily allowance."""
    now = time.time()
    minute_key, day_key = _keys(ip, now)
    if await _incr(minute_key, 70, now, http) > per_minute:
        return "minute"
    if await _incr(day_key, 90_000, now, http) > per_day:
        return "day"
    return None


def reset() -> None:
    """For tests."""
    _memory.clear()
