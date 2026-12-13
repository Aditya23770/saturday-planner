"""Tool: search the web for what is on this weekend.

This is the fresh part of the data. Order of preference:
1. Firecrawl search, restricted to event and listings sites (FIRECRAWL_API_KEY).
2. Tavily search (SEARCH_API_KEY).
3. A keyless search, best effort.
Every result is a lead with a link, never a fact: the plan says "check the link" and costs come from the
typical-cost table, not from the snippet.
"""

import asyncio
import hashlib
import os
import re
import time
from datetime import date

import httpx

from app.contracts import Candidate
from app.tools.costs import typical

# Listing sites the search is limited to. Overridable with EVENT_DOMAINS_IN / EVENT_DOMAINS_GLOBAL (comma-separated).
INDIA_SITES = [d.strip() for d in os.getenv("EVENT_DOMAINS_IN", "allevents.in,district.in,bookmyshow.com,highape.com").split(",") if d.strip()]
GLOBAL_SITES = [d.strip() for d in os.getenv("EVENT_DOMAINS_GLOBAL", "eventbrite.com,allevents.in,timeout.com,dice.fm").split(",") if d.strip()]
SCRAPE = os.getenv("EVENTS_SCRAPE", "1") != "0"   # read the result pages too, so the planner sees real details
RESULTS = int(os.getenv("EVENTS_RESULTS", "3") or 3)   # the most pages one search may read (credits scale with it)
EVENT_WORDS = {"music", "theatre", "comedy", "movies", "games"}
CACHE_SECONDS = 6 * 3600
PAGES: dict[str, dict] = {}   # url -> {title, url, markdown}: the scraped pages, kept for the research summary
# Travel and booking pages are research for getting there and the nights, never an event to go to.
TRAVEL_PAGE = re.compile(r"\b(flights?|airfares?|air tickets?|cheap flights?|airlines?|hotels? in|hotels|hotel deals|holiday packages?|"
                         r"tour packages?|trip cost|visa|itinerary for \d|\d+ ?(days?|nights?) (trip|itinerary|package))\b", re.I)
TRAVEL_SITES = ("ixigo.", "makemytrip.", "skyscanner.", "kayak.", "cheapflights.", "expedia.", "goibibo.", "cleartrip.",
                "booking.com", "agoda.", "airbnb.", "yatra.", "easemytrip.", "trip.com", "thrillophilia.",
                "traveltriangle.", "pickyourtrail.", "tripadvisor.", "momondo.", "google.com/travel")
LISTICLE = re.compile(r"\b(best|top \d+|restaurants|places to (visit|eat)|things to do|to visit)\b", re.I)
CLOCK = re.compile(r"\b(\d{1,2})(?:[:.](\d{2}))?\s*(am|pm)\b", re.I)


def start_time(text: str) -> str:
    """The time an event starts, when its title or snippet gives one ("from 7:30 PM", "8pm onwards"), as HH:MM."""
    m = CLOCK.search(text or "")
    if not m:
        return ""
    hour, minute = int(m.group(1)), int(m.group(2) or 0)
    if not (1 <= hour <= 12 and minute < 60):
        return ""
    hour = hour % 12 + (12 if m.group(3).lower() == "pm" else 0)
    return f"{hour:02d}:{minute:02d}"


TRAVEL_QUERY = re.compile(r"\b(flights?|airfare|hotels?|hostels?|stays?|packages?|visa)\b", re.I)


def is_travel_page(title: str, url: str) -> bool:
    low = url.lower()
    return (any(site in low for site in TRAVEL_SITES) or bool(TRAVEL_PAGE.search(title or ""))
            or bool(LISTICLE.search(title or "") and ("/blog" in low or "/article" in low or "/guide" in low)))
_CACHE: dict[str, tuple[float, list[Candidate], str]] = {}
NOISE = re.compile(r"\b(login|sign in|privacy|careers|terms)\b", re.I)


LISTING = re.compile(r"\b(book tickets|things to do|events? (in|this|near)|this weekend|upcoming|top \d+|best \d+|"
                     r"what'?s on|calendar|all events|shows? live in|movie tickets|showtimes|online booking|"
                     r"comedy shows in|concerts in|plays in|events today)\b", re.I)
LISTING_PATHS = ("/explore/",)                       # bookmyshow's browse pages
LISTING_ENDS = ("/events", "/this-weekend", "/movies", "/plays", "/comedy-shows", "/concerts")
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
# festivals that fall in set months, so a page about one is stale the rest of the year
FESTIVALS = {r"dev (deepawali|diwali)|diwali|deepavali|chhath": {10, 11}, r"\bholi\b": {2, 3},
             r"navratri|durga puja|dussehra|garba": {9, 10}, r"ganesh chaturthi|ganeshotsav": {8, 9},
             r"christmas": {12}, r"new year'?s? eve": {12}, r"onam": {8, 9}, r"pongal|sankranti|lohri": {1}}


def is_listing(title: str, url: str) -> bool:
    """True for a page that lists many events rather than describing one."""
    path = url.split("?")[0].rstrip("/").lower()
    if LISTING.search(title) or path.endswith(LISTING_ENDS) or "-this-weekend-" in path:
        return True
    return any(p in path + "/" for p in LISTING_PATHS)


def is_stale(title: str, note: str, days: list[date]) -> bool:
    """True when a lead names a festival or a year that is not on the plan's days, or its title or link names a
    day that is not one of them. A note's dates are left alone, since a run of shows lists many."""
    low = f"{title} {note}".lower()
    if not days:
        return False
    months = {d.month for d in days}
    for pattern, when in FESTIVALS.items():
        if re.search(pattern, low) and not (when & months):
            return True
    years = {int(y) for y in re.findall(r"\b(20[2-3]\d)\b", low)}
    if years and not (years & {d.year for d in days}):
        return True
    for m in re.finditer(r"\b(\d{1,2})(?:st|nd|rd|th)?[\s-]+(" + "|".join(MONTHS) + r")[a-z]*\b|\b("
                         + "|".join(MONTHS) + r")[a-z]*[\s-]+(\d{1,2})(?:st|nd|rd|th)?\b", title.lower()):
        day_n = int(m.group(1) or m.group(4))
        month = MONTHS.index((m.group(2) or m.group(3))[:3]) + 1
        if 1 <= day_n <= 31 and not any(d.month == month and d.day == day_n for d in days):
            return True
    return False


def sites_for(currency: str) -> list[str]:
    return INDIA_SITES if currency == "INR" else GLOBAL_SITES


def build_queries(city: str, interests: list[str], day: str, extra: list[str]) -> list[str]:
    """One query keeps search cost and latency down; the model's own query wins when it names the city."""
    topics = [i for i in interests if i not in ("food", "walks")][:2] or ["things to do"]
    when = _human_day(day)
    own = [q for q in extra if city.lower() in q.lower()]
    return (own or [f"{' and '.join(topics)} events in {city} {when}".strip()])[:1]


def _human_day(day: str) -> str:
    from datetime import date
    if ".." in day:   # a span of days: "19 to 21 December 2026"
        try:
            a, b = (date.fromisoformat(x) for x in day.split(".."))
            return f"{a.day} to {b.day} {b.strftime('%B %Y')}" if a.month == b.month else \
                f"{a.day} {a.strftime('%B')} to {b.day} {b.strftime('%B %Y')}"
        except ValueError:
            return "this weekend"
    try:
        d = date.fromisoformat(day)
    except ValueError:
        return "this weekend"
    return d.strftime("%d %B %Y").lstrip("0")


def pages_needed(asked: int | None, interests: list[str]) -> int:
    """How many pages to read. The model decides (0 to 3); without it, 1, or 2 when events are the point."""
    if asked is not None:
        return max(0, min(RESULTS, asked))
    return min(RESULTS, 2 if EVENT_WORDS & set(interests) else 1)


async def _firecrawl(query: str, sites: list[str], key: str, http: httpx.AsyncClient, timeout: float,
                     limit: int) -> list[dict]:
    scoped = f"{query} ({' OR '.join('site:' + s for s in sites)})"
    headers = {"Authorization": f"Bearer {key}"}
    response = await http.post("https://api.firecrawl.dev/v2/search", headers=headers,
                               json=_firecrawl_body(scoped, limit), timeout=timeout)
    if response.status_code == 404:
        response = await http.post("https://api.firecrawl.dev/v1/search", headers=headers,
                                   json={"query": scoped, "limit": limit}, timeout=timeout)
    response.raise_for_status()
    body = response.json()
    data = body.get("data") if isinstance(body, dict) else None
    rows = data.get("web", []) if isinstance(data, dict) else (data or [])
    rows = [r for r in rows if isinstance(r, dict)]
    for r in rows:
        if r.get("markdown") and str(r.get("url", "")).startswith("http"):
            if len(PAGES) > 60:
                PAGES.pop(next(iter(PAGES)))
            PAGES[r["url"]] = {"title": (r.get("title") or "")[:200], "url": r["url"], "markdown": r["markdown"]}
    return [{"title": r.get("title", ""), "url": r.get("url", ""),
             "snippet": excerpt(r.get("markdown") or "") or r.get("description", "")} for r in rows]


def _firecrawl_body(query: str, limit: int = RESULTS) -> dict:
    body = {"query": query, "limit": limit, "sources": ["web"]}
    if SCRAPE:
        body["scrapeOptions"] = {"formats": ["markdown"], "onlyMainContent": True}
    return body


DATE_HINT = re.compile(r"\b(mon|tue|wed|thu|fri|sat|sun)[a-z]*\b|\b\d{1,2}\s?(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)|"
                       r"\b\d{1,2}(:\d\d)?\s?(am|pm)\b|₹|\brs\.?\s?\d|\$\d|venue|tickets?", re.I)


def excerpt(markdown: str, limit: int = 260) -> str:
    """The few lines of a scraped page that carry dates, times, prices or the venue: the planner's evidence."""
    lines = [re.sub(r"[#*_>\[\]()!|`]+", " ", ln).strip() for ln in markdown.splitlines()]
    lines = [re.sub(r"https?://\S+", "", ln) for ln in lines if 12 <= len(ln) <= 220]
    picked = [ln.strip() for ln in lines if DATE_HINT.search(ln)][:4]
    return re.sub(r"\s+", " ", "; ".join(picked))[:limit]


async def _tavily(query: str, sites: list[str], key: str, http: httpx.AsyncClient, timeout: float,
                  limit: int) -> list[dict]:
    response = await http.post("https://api.tavily.com/search", timeout=timeout, json={
        "api_key": key, "query": query, "max_results": limit, "include_domains": sites})
    response.raise_for_status()
    return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("content", "")}
            for r in response.json().get("results", []) if isinstance(r, dict)]


async def _keyless(query: str, limit: int) -> list[dict]:
    def run() -> list[dict]:
        from ddgs import (
            DDGS,  # imported lazily: it is only needed on this fallback path
        )
        rows = DDGS().text(query, max_results=limit, timelimit="w")
        return [{"title": r.get("title", ""), "url": r.get("href", ""), "snippet": r.get("body", "")} for r in rows]
    return await asyncio.wait_for(asyncio.to_thread(run), timeout=7)


def pages_for(candidates: list[Candidate]) -> list[dict]:
    """The scraped pages behind these event leads, for the research summary."""
    return [PAGES[c.url] for c in candidates if c.url in PAGES]


async def search_events(city: str, interests: list[str], day: str, currency: str, extra_queries: list[str],
                        firecrawl_key: str, search_key: str, http: httpx.AsyncClient,
                        timeout: float = 14, pages: int | None = None) -> tuple[list[Candidate], str]:
    """Returns event leads and which search provider answered. pages=0 skips the web entirely."""
    limit = pages_needed(pages, interests)
    if limit == 0:
        return [], "skipped"
    extra_queries = [q for q in extra_queries if not TRAVEL_QUERY.search(q)]   # flights and hotels go to research
    queries = build_queries(city, interests, day, extra_queries)
    sites = sites_for(currency)
    key = f"{city}|{day}|{limit}|{'|'.join(queries)}"
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1], hit[2] + " (cached)"
    if firecrawl_key:
        provider, call = "Firecrawl", lambda q: _firecrawl(q, sites, firecrawl_key, http, timeout, limit)
    elif search_key:
        provider, call = "Tavily", lambda q: _tavily(q, sites, search_key, http, timeout, limit)
    else:
        provider, call = "web search", lambda q: _keyless(q, limit)
    results = await asyncio.gather(*(call(q) for q in queries), return_exceptions=True)
    from app.contracts import SearchHit, valid_rows
    rows = [r for batch in results if isinstance(batch, list) for r in valid_rows(SearchHit, batch, provider)]
    if not rows and all(isinstance(b, Exception) for b in results):
        raise results[0]  # type: ignore[misc]
    cost, minutes, _ = typical("event", currency)
    seen, out = set(), []
    for row in rows:
        url, title = (row.get("url") or "").strip(), (row.get("title") or "").strip()
        if not url.startswith("http") or not title or NOISE.search(title) or url in seen or is_travel_page(title, url):
            continue
        seen.add(url)
        begins = start_time(f"{title} {row.get('snippet') or ''}")
        hour = int(begins[:2]) if begins else -1
        out.append(Candidate(
            opens=begins, best_time="night" if hour >= 19 else "evening" if hour >= 16 else "",
            id="evt-" + hashlib.sha1(url.encode()).hexdigest()[:8], name=title[:90], kind="event", category="event",
            cost_pp=cost, duration_min=minutes, indoor=True, source=provider, url=url[:300],
            note=(row.get("snippet") or "")[:260],
        ))
    out = out[:limit]
    _CACHE[key] = (time.time(), out, provider)
    return out, provider
