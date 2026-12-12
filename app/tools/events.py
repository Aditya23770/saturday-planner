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
import re

import httpx

from app.schemas import Candidate
from app.tools.costs import typical

INDIA_SITES = ["allevents.in", "district.in", "insider.in", "bookmyshow.com", "highape.com", "skillboxes.com", "lbb.in"]
GLOBAL_SITES = ["eventbrite.com", "allevents.in", "timeout.com", "dice.fm", "meetup.com"]
NOISE = re.compile(r"\b(login|sign in|privacy|careers|terms)\b", re.I)


def sites_for(currency: str) -> list[str]:
    return INDIA_SITES if currency == "INR" else GLOBAL_SITES


def build_queries(city: str, interests: list[str], day: str, extra: list[str]) -> list[str]:
    topics = [i for i in interests if i not in ("food", "walks")][:2] or ["things to do"]
    month = day[:7] if day else ""
    queries = [f"{t} events in {city} this weekend {month}".strip() for t in topics]
    queries += [q for q in extra if city.lower() in q.lower()]
    return list(dict.fromkeys(queries))[:2]


async def _firecrawl(query: str, sites: list[str], key: str, http: httpx.AsyncClient) -> list[dict]:
    scoped = f"{query} ({' OR '.join('site:' + s for s in sites)})"
    headers = {"Authorization": f"Bearer {key}"}
    response = await http.post("https://api.firecrawl.dev/v2/search", headers=headers,
                               json={"query": scoped, "limit": 6, "tbs": "qdr:m"}, timeout=8)
    if response.status_code == 404:
        response = await http.post("https://api.firecrawl.dev/v1/search", headers=headers,
                                   json={"query": scoped, "limit": 6}, timeout=8)
    response.raise_for_status()
    data = response.json().get("data")
    rows = data.get("web", []) if isinstance(data, dict) else (data or [])
    return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("description", "")} for r in rows]


async def _tavily(query: str, sites: list[str], key: str, http: httpx.AsyncClient) -> list[dict]:
    response = await http.post("https://api.tavily.com/search", timeout=8, json={
        "api_key": key, "query": query, "max_results": 6, "include_domains": sites})
    response.raise_for_status()
    return [{"title": r.get("title", ""), "url": r.get("url", ""), "snippet": r.get("content", "")}
            for r in response.json().get("results", [])]


async def _keyless(query: str) -> list[dict]:
    def run() -> list[dict]:
        from ddgs import DDGS  # imported lazily: it is only needed on this fallback path
        rows = DDGS().text(query, max_results=6, timelimit="w")
        return [{"title": r.get("title", ""), "url": r.get("href", ""), "snippet": r.get("body", "")} for r in rows]
    return await asyncio.wait_for(asyncio.to_thread(run), timeout=7)


async def search_events(city: str, interests: list[str], day: str, currency: str, extra_queries: list[str],
                        firecrawl_key: str, search_key: str, http: httpx.AsyncClient) -> tuple[list[Candidate], str]:
    """Returns event leads and which search provider answered."""
    queries = build_queries(city, interests, day, extra_queries)
    sites = sites_for(currency)
    if firecrawl_key:
        provider, call = "Firecrawl", lambda q: _firecrawl(q, sites, firecrawl_key, http)
    elif search_key:
        provider, call = "Tavily", lambda q: _tavily(q, sites, search_key, http)
    else:
        provider, call = "web search", _keyless
    results = await asyncio.gather(*(call(q) for q in queries), return_exceptions=True)
    rows = [r for batch in results if isinstance(batch, list) for r in batch]
    if not rows and all(isinstance(b, Exception) for b in results):
        raise results[0]  # type: ignore[misc]
    cost, minutes, _ = typical("event", currency)
    seen, out = set(), []
    for row in rows:
        url, title = (row.get("url") or "").strip(), (row.get("title") or "").strip()
        if not url.startswith("http") or not title or NOISE.search(title) or url in seen:
            continue
        seen.add(url)
        out.append(Candidate(
            id="evt-" + hashlib.sha1(url.encode()).hexdigest()[:8], name=title[:90], kind="event", category="event",
            cost_pp=cost, duration_min=minutes, indoor=True, source=provider, url=url[:300],
            note=(row.get("snippet") or "")[:220],
        ))
    return out[:6], provider
