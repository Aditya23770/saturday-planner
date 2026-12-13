"""Per-session memory in Redis (REDIS_URL).

Every key is `saunter:{session}:{name}`, where the session is a random id the browser makes for one
conversation. Nothing is shared between sessions: one person's places, trip and turns are never read for
another. Every key expires on its own, and the store never runs a command that touches keys outside its own
session (no FLUSHDB, no KEYS over the whole database), because the same Redis may serve other apps.

What it keeps, per session:
- places:{...}  the places found for a spot, so a follow-up skips the map search
- events:{...}  the event leads found, so a follow-up spends no more web-search credits
- trip          the whole trip on screen, every day, with the trip's own budget
- turns         the last few asks and answers, a sliding window the preferences step and the planner read

Redis is a speed-up and a memory, never a dependency: with no REDIS_URL, no session or any Redis error, every
call quietly returns nothing and planning goes on as before.
"""

import json
import logging
import re

logger = logging.getLogger(__name__)

PREFIX = "saunter"
TTL_SECONDS = 6 * 3600          # a conversation's memory lasts six hours from its last use
TURNS_KEPT = 12                 # the sliding window: the last 12 turns (6 asks and 6 answers)
_SESSION = re.compile(r"^[A-Za-z0-9_-]{8,64}$")
_NAME = re.compile(r"^[A-Za-z0-9_.:,|-]{1,160}$")
_CLIENTS: dict[str, object] = {}


def clean_url(url: str) -> str:
    """The redis:// address inside what was pasted: spaces, quotes or a whole `redis-cli -u ...` line around it."""
    u = (url or "").strip().strip("\"'").strip()
    m = re.search(r"rediss?://[^\s\"']+", u)
    return m.group(0) if m else u


def url_shape(url: str) -> str:
    """What kind of address it is, for the logs, without any of the address itself (it holds a password)."""
    m = re.match(r"\s*[\"']?([A-Za-z][A-Za-z0-9+.-]{0,15})://", url or "")
    return f"{m.group(1).lower()}://" if m else "no scheme"


_WARNED: set[str] = set()


def _client(url: str):
    """One connection pool per URL for the life of the function instance."""
    if url not in _CLIENTS:
        import redis.asyncio as redis   # imported here so the app runs without the package when Redis is off
        try:
            _CLIENTS[url] = redis.from_url(clean_url(url), decode_responses=True, socket_timeout=2.5,
                                           socket_connect_timeout=2.5, health_check_interval=30)
        except ValueError:
            if url not in _WARNED:
                _WARNED.add(url)
                logger.warning("REDIS_URL is not a redis:// or rediss:// address (it starts with %s)", url_shape(url))
            raise
    return _CLIENTS[url]


class Store:
    def __init__(self, url: str, session: str) -> None:
        self.session = session if session and _SESSION.match(session) else ""
        self.on = bool(url and self.session)
        self._url = url

    def key(self, name: str) -> str:
        if not _NAME.match(name):
            raise ValueError(f"bad key name {name!r}")
        return f"{PREFIX}:{self.session}:{name}"

    async def _run(self, what: str, fn):
        if not self.on:
            return None
        try:
            return await fn(_client(self._url))
        except Exception as exc:   # Redis down, slow or misconfigured: plan without it
            logger.info("redis %s skipped (%s)", what, exc.__class__.__name__)
            return None

    async def get_json(self, name: str):
        raw = await self._run(f"get {name}", lambda r: r.get(self.key(name)))
        if not raw:
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return None

    async def set_json(self, name: str, value, ttl: int = TTL_SECONDS) -> bool:
        text = json.dumps(value, ensure_ascii=False, default=str)
        return bool(await self._run(f"set {name}", lambda r: r.set(self.key(name), text, ex=ttl)))

    async def add_turn(self, role: str, text: str) -> None:
        """Append one turn to the session's sliding window and keep only the newest TURNS_KEPT."""
        item = json.dumps({"role": role, "text": (text or "")[:600]}, ensure_ascii=False)
        k = self.key("turns")

        async def go(r):
            async with r.pipeline(transaction=True) as p:
                p.rpush(k, item)
                p.ltrim(k, -TURNS_KEPT, -1)
                p.expire(k, TTL_SECONDS)
                return await p.execute()
        await self._run("add turn", go)

    async def turns(self, last: int = TURNS_KEPT) -> list[dict]:
        rows = await self._run("read turns", lambda r: r.lrange(self.key("turns"), -max(1, last), -1)) or []
        out = []
        for row in rows:
            try:
                t = json.loads(row)
            except ValueError:
                continue
            if isinstance(t, dict) and t.get("role") in ("user", "assistant"):
                out.append({"role": t["role"], "text": str(t.get("text", ""))[:600]})
        return out

    async def names(self) -> list[str]:
        """This session's own key names (a SCAN limited to its prefix, never the whole database)."""
        prefix = f"{PREFIX}:{self.session}:"

        async def go(r):
            return [k[len(prefix):] async for k in r.scan_iter(match=prefix + "*", count=100)]
        return sorted(await self._run("list keys", go) or [])


def trip_record(plan: dict, prefs: dict, ask: str, budget: float | None, sent_prefs: dict | None = None) -> dict:
    """The whole trip as the person sees it, small enough to hand back to the planner on a follow-up. It also
    keeps what the browser holds for the plan on screen (its prefs and day 1's stops), so a follow-up after a
    reload, when the browser has forgotten, still changes this trip instead of starting over."""
    days = [plan] + list(plan.get("extra_days") or [])
    stops = list(plan.get("stops") or [])[:8]
    return {
        "previous": {"prefs": sent_prefs or {}, "stop_ids": [s.get("candidate_id", "") for s in stops],
                     "stop_names": [s.get("title", "") for s in stops]},
        "ask": (ask or "")[:400],
        "city": prefs.get("city", ""),
        "start": prefs.get("date", ""),
        "days_asked": prefs.get("days", 1),
        "budget": budget,
        "currency": prefs.get("currency", ""),
        "days": [{"label": d.get("day_label") or d.get("title", ""), "title": d.get("title", ""),
                  "stops": [s.get("title", "") for s in d.get("stops") or []]} for d in days],
    }


def trip_text(trip: dict | None) -> str:
    """The trip on screen in a few lines, for the planner's context."""
    if not trip or not trip.get("days"):
        return ""
    asked = f", first asked as: \"{trip['ask']}\"" if trip.get("ask") else ""
    lines = [f"The trip on screen ({len(trip['days'])} of {trip.get('days_asked', len(trip['days']))} days asked{asked})."
             " Keep every day the change doesn't name as it is, with the same places:"]
    for n, d in enumerate(trip["days"], 1):
        label = f" ({d['label']})" if d.get("label") else ""
        lines.append(f"- Day {n}{label}: " + ", ".join(d.get("stops") or []))
    return "\n".join(lines)
