"""Web research in two steps: Firecrawl finds pages and scrapes them, then a model reads the pages and keeps only
what the trip needs (fares, stay prices, daily costs, dates, venues, hours), each fact with the page it came from.

The summary goes to the planner (which decides which tools to call and what context to build) and to the writer.
Pages are cleaned and cut before the model sees them, results are cached, and the number of pages is capped,
because every scraped page spends Firecrawl credits."""

from __future__ import annotations

import os
import re
import time

import httpx

from app.contracts.models import Preferences
from app.contracts.tool_io import ResearchOut, WebPlacesOut
from app.core.llm import LLMClient, LLMError
from app.tools import fx
from app.prompts import load

PAGES = int(os.getenv("RESEARCH_PAGES", "2") or 2)            # pages one trip search scrapes (credits scale with it)
SEARCH_SECONDS = float(os.getenv("RESEARCH_SEARCH_SECONDS", "15") or 15)   # how long the search and scrape may take
PAGE_CHARS = int(os.getenv("RESEARCH_PAGE_CHARS", "5000") or 5000)   # what the summariser reads of each page
MAX_TOKENS = int(os.getenv("RESEARCH_MAX_TOKENS", "1500") or 1500)   # the summary's ceiling
CACHE_SECONDS = 12 * 3600
_CACHE: dict[str, tuple[float, list[dict]]] = {}
_SUMMARY_CACHE: dict[str, tuple[float, ResearchOut]] = {}

TRAVEL_WORDS = re.compile(r"\b(flights?|airfare|fares?|hotels?|hostels?|stay|packages?|visa|trip cost|budget)\b", re.I)


MAX_QUERIES = int(os.getenv("RESEARCH_MAX_QUERIES", "5") or 5)   # searches for a new trip, all run at once
# how a person would put each interest into an itinerary search
_INTEREST_WORDS = {"art": "art museums", "history": "old town history", "food": "food markets cafes",
                   "walks": "parks walks", "views": "viewpoints", "adventure": "treks hikes",
                   "spiritual": "temples churches", "shopping": "markets", "nightlife": "bars nightlife",
                   "beach": "beaches", "music": "live music", "wellness": "spa", "books": "bookshops"}


def itinerary_query(place: str, prefs: Preferences, days: int = 0) -> str:
    words = " ".join(dict.fromkeys(_INTEREST_WORDS.get(i, i) for i in prefs.interests[:3]))
    length = f"{days} day " if days > 1 else ""
    return f"{place} {length}itinerary best places {words}".strip()[:160]


def trip_queries(prefs: Preferences, origin: str, city: str) -> list[str]:
    """Every search a new trip away needs, in one list run at once: what getting there costs, what the nights and
    the days cost, then an itinerary search for each city of the trip (the places to plan the days from). The
    parser's travel query wins for getting there. Cost queries come first; itinerary queries follow."""
    asked = [q for q in (prefs.travel_queries or []) if q.strip()]
    if prefs.plan_type != "trip_away" or not city:
        return asked[:1]
    when = ""
    if prefs.date:
        try:
            from datetime import date
            when = " " + date.fromisoformat(prefs.date).strftime("%B %Y")
        except ValueError:
            when = ""
    start = f" from {origin}" if origin and origin.lower() != city.lower() else ""
    getting_there = asked[0] if asked else (f"{origin} to {city} train bus flight fare{when}" if start
                                            else f"{city} trip cost{when} flights")
    # what getting there costs and what the nights and days cost, then the places for each city of the trip
    cities = [city] + [c for c in (prefs.route or []) if c.lower() != city.lower()]
    first_days = min(7, max(prefs.days, 1)) if not prefs.route else 0
    places = [itinerary_query(c, prefs, first_days if n == 0 else 0) for n, c in enumerate(cities)]
    return ([getting_there, f"{city} budget hotel guest house price per night and food cost per day{when}"]
            + places)[:MAX_QUERIES]


def is_itinerary(query: str) -> bool:
    return " itinerary best places" in query


def clean(markdown: str, limit: int = PAGE_CHARS) -> str:
    """A scraped page with images, link targets and menus taken out, cut to what the summariser reads."""
    text = re.sub(r"!\[[^\]]*\]\([^)]*\)", " ", markdown or "")          # images
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)                   # links keep their words
    text = re.sub(r"https?://\S+", " ", text)
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if len(ln) >= 3 and not re.fullmatch(r"[#*_\-|>\s]+", ln)]
    out = re.sub(r"[ \t]+", " ", "\n".join(lines))
    return out[:limit]


async def scrape_search(query: str, key: str, http: httpx.AsyncClient, timeout: float = SEARCH_SECONDS,
                        limit: int = PAGES) -> list[dict]:
    """Firecrawl search with each result scraped in the same call. Returns [{title, url, markdown}]."""
    hit = _CACHE.get(f"{query}|{limit}")
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    body = {"query": query, "limit": limit, "sources": ["web"], "timeout": int(timeout * 1000) - 500,
            "scrapeOptions": {"formats": ["markdown"], "onlyMainContent": True, "maxAge": 7 * 24 * 3600 * 1000}}
    response = await http.post("https://api.firecrawl.dev/v2/search", json=body, timeout=timeout,
                               headers={"Authorization": f"Bearer {key}"})
    response.raise_for_status()
    data = response.json().get("data")
    rows = data.get("web", []) if isinstance(data, dict) else (data or [])
    pages = [{"title": (r.get("title") or "")[:200], "url": r.get("url", ""), "markdown": r.get("markdown") or ""}
             for r in rows if isinstance(r, dict) and str(r.get("url", "")).startswith("http")]
    pages = [p for p in pages if p["markdown"].strip()]
    _CACHE[f"{query}|{limit}"] = (time.time(), pages)
    return pages


async def places_from_pages(llm: LLMClient, prefs: Preferences, pages: list[dict], origin: str, city: str,
                            limit_pages: int = 8) -> WebPlacesOut | None:
    """One model call reads the itinerary pages and returns the places they recommend, each with its page. The
    planner gets the summary and plans from these places; nothing is placed on a map by rules."""
    pages = [p for p in pages if p.get("markdown")][:limit_pages]
    if not pages:
        return None
    body = "\n\n".join(f"<page n={i + 1} url=\"{p.get('url', '')}\" title=\"{p.get('title', '')}\">\n{clean(p['markdown'], 4000)}\n</page>"
                       for i, p in enumerate(pages))
    route = ", ".join([city] + list(prefs.route or []))
    user = _brief(prefs, origin, city) + f"\nCities, in order: {route}\n\nPages:\n" + body
    try:
        out = await llm.chat_contract(load("itinerary"), user, WebPlacesOut, max_tokens=2200,
                                      temperature=0.1, label="itinerary")
    except LLMError:
        return None
    known = {p.get("url", "") for p in pages}
    out.places = [p for p in out.places if p.url in known]
    return out


def _brief(prefs: Preferences, origin: str, city: str) -> str:
    return (f"Request: {prefs.request or ''}\n"
            f"Trip: {prefs.plan_type or 'outing'} in {city}" + (f" from {origin}" if origin else "")
            + f", {prefs.days} day(s), {prefs.people} people, date {prefs.date or 'not set'}, "
            f"budget {prefs.budget:g} {prefs.currency} in total, interests {', '.join(prefs.interests) or 'none'}, "
            f"vegetarian {prefs.vegetarian}, avoid crowds {prefs.avoid_crowds}.")


async def summarise(llm: LLMClient, prefs: Preferences, pages: list[dict], origin: str, city: str) -> ResearchOut | None:
    """One model call reads the pages and returns the trip-relevant facts, each with its page."""
    pages = [p for p in pages if p.get("markdown")][: PAGES + 3]
    if not pages:
        return None
    key = "|".join(sorted(p["url"] for p in pages)) + "|" + (prefs.request or "")
    hit = _SUMMARY_CACHE.get(key)
    if hit and time.time() - hit[0] < CACHE_SECONDS:
        return hit[1]
    body = "\n\n".join(f"<page n={i + 1} url=\"{p.get('url', '')}\" title=\"{p.get('title', '')}\">\n{clean(p['markdown'])}\n</page>"
                       for i, p in enumerate(pages))
    user = _brief(prefs, origin, city) + "\n\nPages:\n" + body
    try:
        out = await llm.chat_contract(load("research"), user, ResearchOut, max_tokens=MAX_TOKENS,
                                      temperature=0.1, label="research")
    except LLMError:
        return None
    known = {p["url"] for p in pages}
    out.facts = [f for f in out.facts if f.url in known]   # a fact must point at a page we gave it
    out.fares = [f for f in out.fares if f.url in known]
    out.prices = [p for p in out.prices if p.url in known]
    for band in ("stay_per_night", "daily_spend"):
        b = getattr(out, band)
        if b and b.url not in known:
            setattr(out, band, None)
    out.sources = [p["url"] for p in pages]
    _SUMMARY_CACHE[key] = (time.time(), out)
    return out


def _money(amount: float, frm: str, currency: str) -> str:
    """"₹2,295 (27 USD)" when the page used another currency, "₹2,295" when it didn't."""
    frm = (frm or currency).upper()
    if frm == currency.upper():
        return f"{amount:,.0f} {frm}"
    c = fx.convert(amount, frm, currency)
    if not c:
        return f"{amount:g} {frm} (no rate for this currency)"
    return f"{c.amount:,.0f} {currency.upper()} ({amount:g} {frm}{'' if c.live else ', typical rate'})"


def as_context(out: ResearchOut | None, limit: int = 6000, currency: str = "INR") -> str:
    """The research as text for the planner and the writer. Every figure is given in the plan's currency, with
    the page's own figure beside it when the page used another one."""
    if not out:
        return ""
    lines = ["Web research (read from scraped pages; every figure has its page, and every price is already in "
             f"{currency.upper()}: use these figures, never convert again):", out.summary]
    for f in out.facts:
        lines.append(f"- {f.text} ({f.url})")
    for f in out.fares:
        lo = _money(f.low, f.currency, currency)
        hi = f" to {_money(f.high, f.currency, currency)}" if f.high and f.high > f.low else ""
        lines.append(f"- Fare, {f.mode}{' one way' if f.one_way else ' return'}: {lo}{hi} ({f.url})")
    for p in out.prices:
        lines.append(f"- {p.label}, per {p.per.replace('_', ' ')}: {_money(p.amount, p.currency, currency)} ({p.url})")
    for name, b in (("Stay per night", out.stay_per_night), ("Spending per person per day", out.daily_spend)):
        if b and b.low:
            lines.append(f"- {name}: {_money(b.low, b.currency, currency)} to "
                         f"{_money(b.high or b.low, b.currency, currency)} ({b.url})")
    rates = sorted({c.upper() for c in [f.currency for f in out.fares] + [p.currency for p in out.prices]
                    + [b.currency for b in (out.stay_per_night, out.daily_spend) if b and b.currency]
                    if c and c.upper() != currency.upper()})
    for code in rates:
        c = fx.convert(1, code, currency)
        if c:
            lines.append(f"- Rate used: 1 {code} = {c.amount:,.2f} {currency.upper()}, {c.note}.")
    return "\n".join(x for x in lines if x)[:limit]


def fare_check(out: ResearchOut | None, mode: str, currency: str, estimate_low: float,
               estimate_high: float) -> tuple[float, float, str] | None:
    """A one-way fare for this mode from the pages, kept only when it is within 0.4 to 1.6 times our estimate."""
    if not out:
        return None
    mid = (estimate_low + estimate_high) / 2 or estimate_low
    seen: list[tuple[float, float, str]] = []
    for f in out.fares:
        if f.mode != mode or f.low <= 0 or convert(1, f.currency, currency) is None:
            continue
        rate = convert(1, f.currency, currency)
        low, high = (f.low * rate, (f.high or f.low) * rate)
        if not f.one_way:
            low, high = low / 2, high / 2
        if mid and 0.4 * mid <= (low + high) / 2 <= 1.6 * mid:
            seen.append((low, high, f.url))
    if not seen:
        return None
    # several pages or several "from" prices for one mode make a range: the cheapest to the dearest seen
    return round(min(x[0] for x in seen)), round(max(x[1] for x in seen)), seen[0][2]


def convert(amount: float, frm: str, to: str) -> float | None:
    """A page's price in the plan's currency at today's rate (a typical one when no live rate is at hand), or
    None for a currency we don't know."""
    out = fx.convert(amount, frm, to)
    return out.amount if out else None


def convert_prices(out: ResearchOut | None, currency: str = "INR") -> None:
    """Fill each price's rupee figure (or the plan's currency) and say which rate made it."""
    if not out:
        return
    for p in out.prices:
        c = fx.convert(p.amount, p.currency, currency)
        if c:
            p.amount_inr = round(c.amount, 2)
            p.rate_note = c.note


def foreign(out: ResearchOut | None, currency: str) -> bool:
    """Whether any figure the pages gave is in another currency, so today's rates are worth fetching."""
    if not out:
        return False
    codes = [f.currency for f in out.fares] + [p.currency for p in out.prices]
    codes += [b.currency for b in (out.stay_per_night, out.daily_spend) if b and b.currency]
    return any(c and c.upper() != currency.upper() for c in codes)


def band_check(band, currency: str, estimate: float, prefer_low: bool = False) -> float | None:
    """A price band in the plan's currency (converted at a typical rate when the page used another), kept only
    when it is 0.4 to 2.5 times our estimate. A budget trip takes the low end of the band, others its middle."""
    if not band or not band.low:
        return None
    low, high = convert(band.low, band.currency, currency), convert(band.high or band.low, band.currency, currency)
    if low is None or high is None:
        return None
    value = low if prefer_low else (low + high) / 2
    return value if not estimate or 0.4 * estimate <= value <= 2.5 * estimate else None


_NOT_AN_ACTIVITY = re.compile(r"\b(hotel|hostel|room|stay|night|flight|airfare|fare|visa|sim|taxi|grab|bus|train|meal|food)\b", re.I)
_ACTIVITY_TAGS = (
    (re.compile(r"theme park|water ?park|skyworld|zip ?line|climb|hik|trek|raft|adventure|cable car|skytrek|jungle|canopy", re.I), "adventure"),
    (re.compile(r"temple|cave|heritage|cultur|museum|mosque|old town|history|tour", re.I), "history"),
    (re.compile(r"market|mall|shopping|bazaar", re.I), "shopping"),
    (re.compile(r"island|beach|snorkel|dive", re.I), "beach"),
)


def activity_candidates(notes, currency: str, have: set[str]) -> list:
    """Things to do that the cost pages priced (a theme park ticket, a caves day tour), as places a longer stay
    can fill a day with. Hotels, fares and meals are left out; each keeps the page it came from."""
    from app.contracts import Candidate
    out = []
    for i, p in enumerate((notes.prices if notes else [])[:12]):
        name = re.sub(r"\s*\(.*?\)\s*", " ", p.label).strip(" -:,")
        if (not p.amount_inr or p.per in ("night", "meal", "one_way", "return") or _NOT_AN_ACTIVITY.search(p.label)
                or name.lower() in have):
            continue
        tags = [tag for rx, tag in _ACTIVITY_TAGS if rx.search(p.label)]
        if not tags:
            continue
        site = re.sub(r"^https?://(www[.])?", "", p.url).split("/")[0]
        out.append(Candidate(id=f"web-act-{i}", name=name[:80], kind="activity", category="attraction",
                             cost_pp=round(p.amount_inr, -1), duration_min=240, indoor=False, tags=tags,
                             source="web", url=p.url, note=f"Price read from {site}; check before you book."))
        have.add(name.lower())
    return out


# what an itinerary page's kind becomes in the plan: (our category, food or activity, interest tag)
_WEB_KIND = {"museum": ("museum", "activity", "art"), "gallery": ("gallery", "activity", "art"),
             "market": ("market", "activity", "shopping"), "cafe": ("cafe", "food", "food"),
             "restaurant": ("restaurant", "food", "food"), "bar": ("pub", "food", "nightlife"),
             "park": ("park", "activity", "walks"), "viewpoint": ("viewpoint", "activity", "views"),
             "heritage": ("heritage", "activity", "history"), "worship": ("worship", "activity", "spiritual"),
             "trek": ("adventure", "activity", "adventure"), "peak": ("peak", "activity", "views"),
             "lake": ("lake", "activity", "walks"), "beach": ("beach", "activity", "beach"),
             "shop": ("market", "activity", "shopping"), "neighbourhood": ("heritage", "activity", "history"),
             "day_trip": ("attraction", "activity", "history")}


def _same_city(a: str, b: str) -> bool:
    a, b = (a or "").strip().lower(), (b or "").strip().lower()
    return not a or not b or a in b or b in a


def web_place_candidates(out: WebPlacesOut | None, city: str, currency: str, have: set[str], tag: str = "") -> list:
    """The places the itinerary pages recommend for this city, as candidates the planner can pick. They have no
    map position (the plan links a map search for each), and each keeps the page it came from."""
    import hashlib
    from app.contracts import Candidate
    from app.tools.costs import typical
    rows = []
    for p in (out.places if out else []):
        name = p.name.strip()
        if not _same_city(p.city, city) or name.lower() in have:
            continue
        cat, kind, interest = _WEB_KIND.get(p.kind, ("attraction", "activity", ""))
        cost, minutes, indoor = typical(cat, currency)
        if cat == "adventure":
            minutes = max(minutes, 300)   # a trek fills most of a day
        site = re.sub(r"^https?://(www[.])?", "", p.url).split("/")[0]
        # a place in another city of the trip carries that city, so its day, its map link and its checks know it
        tags = ([interest] if interest else []) + ([f"city:{tag}"] if tag else [])
        rows.append(Candidate(id="web-" + hashlib.sha1(f"{city}|{name}".lower().encode()).hexdigest()[:8],
                              name=name[:80], kind=kind, category=cat,
                              area=", ".join(x for x in (p.area, tag) if x)[:80], cost_pp=cost,
                              duration_min=minutes, indoor=indoor, tags=tags, source="web",
                              url=p.url, note=(p.note or f"Recommended by {site}.")[:200]))
        have.add(name.lower())
    return rows[:30]


def places_by_city(out: WebPlacesOut | None, cities: list[str]) -> dict[str, list[str]]:
    """The recommended places for each of the other cities of a trip, for the week outline."""
    got: dict[str, list[str]] = {c: [] for c in cities}
    for p in (out.places if out else []):
        for c in cities:
            if p.city and _same_city(p.city, c) and p.name not in got[c]:
                got[c].append(p.name)
    return got


def itinerary_context(out: WebPlacesOut | None, limit: int = 3500) -> str:
    """The itinerary pages, summarised, for the planner: the overview, then each recommended place by city."""
    if not out:
        return ""
    lines = ["What travel sites' itineraries recommend (places without a map pin are fine to plan; use their names):"]
    if out.summary:
        lines.append(out.summary.strip())
    for p in out.places:
        bits = [p.name, p.kind, p.area, p.note]
        lines.append(f"- {p.city + ': ' if p.city else ''}" + ", ".join(b for b in bits if b))
    return "\n".join(lines)[:limit]
