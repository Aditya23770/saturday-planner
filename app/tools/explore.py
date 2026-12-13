"""Tools that go back out for more context when what was gathered first is not enough.

The context builder fetches places, weather and events once. When something the user asked for is missing
(no temple came back for "temples and ghats in Varanasi"), the planner agent can rebuild the context itself:

- getPlaceSummary  what a city or a place is about, from Wikipedia: the place's persona. Free.
- findNearby       a fresh OpenStreetMap search for one kind of place, wider than the first search. Free.
- searchWeb        a web search (Firecrawl) written the way a person would type it, for what the map lacks.
                   It costs credits, so a request gets at most one, shared by the planner and the writer.
- addPlaces        puts places named in those results on the map (Nominatim), so the plan can use them.

Every place added this way is a Candidate like any other: the checker holds it to the same limits, and the
app, not the model, works out its time and cost.
"""

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass, field

import httpx

from app.contracts import Candidate
from app.tools.costs import typical
from app.tools.geo import USER_AGENT, haversine_km

WIKI_SEARCH = "https://en.wikipedia.org/w/api.php"
WIKI_SUMMARY = "https://en.wikipedia.org/api/rest_v1/page/summary/"
NOMINATIM = "https://nominatim.openstreetmap.org/search"
_CACHE: dict[str, tuple[float, object]] = {}
CACHE_SECONDS = 24 * 3600

# the category a place gets when a search for this kind of thing found it
KIND_CATEGORY = {"spiritual": "worship", "beach": "beach", "views": "viewpoint", "history": "heritage",
                 "art": "museum", "music": "music_venue", "comedy": "comedy", "theatre": "theatre",
                 "movies": "cinema", "walks": "park", "shopping": "market", "books": "bookshop",
                 "games": "arcade", "kids": "playground", "nightlife": "pub", "wellness": "spa", "food": "restaurant",
                 "adventure": "adventure"}
# what a city's summary says it is known for, read as interests (the place persona)
KNOWN_FOR = {
    "spiritual": r"\b(temples?|ghats?|pilgrim\w*|holy|sacred|shrines?|mosques?|churches|cathedral|monaster\w*|aarti)\b",
    "beach": r"\b(beach(es)?|coast(al|line)?|seaside|sea ?front)\b",
    "history": r"\b(forts?|palaces?|heritage|historic\w*|monuments?|ruins|dynasty|colonial|old city)\b",
    "views": r"\b(hills?|hill station|mountains?|peaks?|viewpoints?|valleys?)\b",
    "walks": r"\b(lakes?|gardens?|parks?|forests?|waterfalls?)\b",
    "food": r"\b(cuisine|street food|food|sweets|biryani)\b",
    "art": r"\b(museums?|galleries|arts?|crafts?)\b",
    "nightlife": r"\b(nightlife|pubs?|bars?|clubs?)\b",
    "music": r"\b(music|classical|festivals?)\b",
    "shopping": r"\b(markets?|bazaars?|shopping|textiles?|silk)\b",
}


@dataclass
class Kit:
    """What the exploring tools need, and how much of each they may still spend in this request."""
    http: httpx.AsyncClient
    city: str
    lat: float
    lon: float
    currency: str
    firecrawl_key: str = ""
    searches_left: int = 1            # web searches (credits) left for this request
    results: int = 2                  # pages read per web search
    nearby_km: float = 15             # widest findNearby search
    adds_left: int = 5                # places addPlaces may still look up (Nominatim asks for 1 a second)
    timeout: float = 8.0
    search_timeout: float = 60.0     # a web search reads its pages too, so it gets longer
    found_names: list[str] = field(default_factory=list)   # names the last searchWeb turned up
    last_kind: str = ""
    seen_urls: set[str] = field(default_factory=set)        # pages a search read, so an idea can cite one
    centres: dict[str, tuple[float, float]] = field(default_factory=dict)   # the other cities of a trip


# what a place is worth buying or trying: the words a page uses for it, and how prices look on the page
_SPECIAL = re.compile(r"\b(famous|known for|must[- ]try|try|taste|dish(es)?|street food|speciality|specialty|local|buy|"
                      r"souvenirs?|shopping|shop|markets?|flea|antiques?|auctions?|vintage|books?(hops?)?|gadgets?|"
                      r"electronics|crafts?|handmade|boutiques?|outlets?|tour|class|workshop|experience)\b", re.I)
_PRICE = re.compile(r"(€|\$|£|¥|₹|\b(eur|usd|gbp|czk|kč|inr|thb|jpy|rs\.?)\b)\s?\d|\d\s?(€|eur|kč|czk|usd)", re.I)

# what each interest adds to the search, so a collector or a reader hears about their kind of shop
_SPECIAL_WORDS = {"books": "bookshops", "art": "art galleries prints", "history": "antiques flea market",
                  "shopping": "shopping streets outlets", "music": "record shops", "food": "famous dishes street food",
                  "tech": "electronics gadgets", "fashion": "fashion boutiques"}


def specials_query(city: str, interests: list[str]) -> str:
    extra = " ".join(dict.fromkeys(_SPECIAL_WORDS[i] for i in interests if i in _SPECIAL_WORDS))
    return re.sub(r"\s+", " ", f"{city} famous local food to try and what to buy souvenirs markets {extra} prices")[:160]


def specials_excerpt(markdown: str, limit: int = 700) -> str:
    """The lines of a page that name a dish, a thing to buy or an experience, prices first."""
    from app.tools.research import clean
    lines = [ln.strip(" -*#") for ln in clean(markdown, 12000).splitlines()]
    lines = [ln for ln in lines if 15 <= len(ln) <= 240 and _SPECIAL.search(ln)]
    priced = [ln for ln in lines if _PRICE.search(ln)]
    rest = [ln for ln in lines if ln not in priced]
    return re.sub(r"\s+", " ", "; ".join(priced[:6] + rest[:6]))[:limit]


async def local_specials(kit: Kit, city: str, interests: list[str]) -> dict:
    """One Firecrawl search for what a city is famous to eat, buy and do, reading the top pages. Uses one of the
    plan's search credits. Returns the pages (title, url, the lines that matter) for the planner to choose from."""
    if not kit.firecrawl_key:
        return {"error": "Web search is not set up here."}
    if kit.searches_left <= 0:
        return {"error": "No web search is left for this plan. Use what you have."}
    city = re.sub(r"\s+", " ", str(city or kit.city)).strip()[:60] or kit.city
    query = specials_query(city, interests)
    key = "specials|" + query.lower()
    hit = _cached(key)
    if hit is None:
        kit.searches_left -= 1
        r = await kit.http.post("https://api.firecrawl.dev/v2/search",
                                headers={"Authorization": f"Bearer {kit.firecrawl_key}"},
                                json={"query": query, "limit": max(1, min(3, kit.results + 1)), "sources": ["web"],
                                      "timeout": int(kit.search_timeout * 1000) - 1000,
                                      "scrapeOptions": {"formats": ["markdown"], "onlyMainContent": True,
                                                        "maxAge": 7 * 24 * 3600 * 1000}},
                                timeout=kit.search_timeout)
        r.raise_for_status()
        body = r.json() if r.content else {}
        data = body.get("data") if isinstance(body, dict) else None
        rows = data.get("web", []) if isinstance(data, dict) else (data or [])
        pages = []
        for row in [x for x in rows if isinstance(x, dict)][:3]:
            url = str(row.get("url") or "")
            if not url.startswith("https://"):
                continue
            lines = specials_excerpt(str(row.get("markdown") or "")) or str(row.get("description") or "")[:300]
            if lines:
                pages.append({"title": str(row.get("title") or "")[:100], "url": url[:300], "excerpt": lines})
        hit = {"city": city, "query": query, "pages": pages}
        _CACHE[key] = (time.time(), hit)
    kit.seen_urls |= {p["url"] for p in hit["pages"]}  # type: ignore[index]
    return hit  # type: ignore[return-value]


def _cached(key: str):
    hit = _CACHE.get(key)
    return hit[1] if hit and time.time() - hit[0] < CACHE_SECONDS else None


def known_for(text: str) -> list[str]:
    low = (text or "").lower()
    scored = [(len(re.findall(p, low)), k) for k, p in KNOWN_FOR.items()]
    return [k for n, k in sorted(scored, reverse=True) if n][:4]


async def place_summary(name: str, http: httpx.AsyncClient, timeout: float = 6.0) -> dict:
    """{"title", "summary", "known_for"} for a city or a place, from Wikipedia. Empty values when not found."""
    key = "wiki|" + name.lower().strip()
    hit = _cached(key)
    if hit is not None:
        return hit  # type: ignore[return-value]
    headers = {"User-Agent": USER_AGENT}
    out = {"title": "", "summary": "", "known_for": []}
    r = await http.get(WIKI_SEARCH, params={"action": "query", "list": "search", "srsearch": name, "srlimit": 1,
                                            "format": "json"}, headers=headers, timeout=timeout)
    r.raise_for_status()
    rows = ((r.json() or {}).get("query") or {}).get("search") or []
    if rows and isinstance(rows[0], dict) and rows[0].get("title"):
        title = str(rows[0]["title"])
        s = await http.get(WIKI_SUMMARY + title.replace(" ", "_"), headers=headers, timeout=timeout)
        if s.status_code == 200:
            body = s.json() or {}
            text = re.sub(r"\s+", " ", str(body.get("extract") or "")).strip()[:700]
            out = {"title": title[:80], "summary": text, "known_for": known_for(text)}
    _CACHE[key] = (time.time(), out)
    return out


def persona_line(city: str, info: dict) -> str:
    """One line the planner reads: what this place is about and what it is known for."""
    if not info or not info.get("summary"):
        return ""
    first = re.split(r"(?<=[.!?])\s+", info["summary"])[:2]
    known = ", ".join(info.get("known_for") or [])
    return f"About {city}: {' '.join(first)[:360]}" + (f" Known for: {known}." if known else "")


# ---------- searchWeb ----------

_ITEM = re.compile(r"^\s*(?:#{1,4}\s*|\d{1,2}[.)]\s*|[-*]\s+\*\*|\*\*)\s*([A-Z][^:|*#\n]{2,58}?)\s*(?:\*\*|:|\s[-–]\s|$)")
_SKIP = re.compile(r"\b(top|best|things|guide|how|why|what|when|where|tips|faq|table|contents|conclusion|"
                   r"introduction|overview|places to|book|ticket|price|timing|hotel|login|sign)\b", re.I)


def place_names(markdown: str, limit: int = 10) -> list[str]:
    """Names of places a travel page lists: numbered items, headings and bold list entries."""
    names: list[str] = []
    for line in (markdown or "").splitlines():
        m = _ITEM.match(line)
        if not m:
            continue
        name = re.sub(r"\s+", " ", m.group(1)).strip(" .,-")
        if len(name.split()) > 7 or _SKIP.search(name) or name.lower() in (n.lower() for n in names):
            continue
        names.append(name)
        if len(names) >= limit:
            break
    return names


async def search_web(kit: Kit, query: str) -> dict:
    """One Firecrawl search across the open web, reading the top pages. Returns titles, links and place names."""
    if not kit.firecrawl_key:
        return {"error": "Web search is not set up here; use findNearby instead."}
    if kit.searches_left <= 0:
        return {"error": "No web search is left for this plan (they are kept for gaps, and the limit is used). Plan with what you have."}
    query = re.sub(r"\s+", " ", str(query or "")).strip()[:160]
    if not query:
        return {"error": "Give a query, written the way a person would search."}
    if not any(c.lower() in query.lower() for c in [kit.city, *kit.centres]):
        query = f"{query} {kit.city}"
    kit.searches_left -= 1
    key = "web|" + query.lower()
    hit = _cached(key)
    if hit is None:
        from app.tools.events import excerpt
        r = await kit.http.post("https://api.firecrawl.dev/v2/search",
                                headers={"Authorization": f"Bearer {kit.firecrawl_key}"},
                                json={"query": query, "limit": max(1, min(5, kit.results)), "sources": ["web"],
                                      # Firecrawl stops a little before us, so a slow page costs that page only
                                      "timeout": int(kit.search_timeout * 1000) - 1000,
                                      "scrapeOptions": {"formats": ["markdown"], "onlyMainContent": True}},
                                timeout=kit.search_timeout)
        r.raise_for_status()
        body = r.json() if r.content else {}
        data = body.get("data") if isinstance(body, dict) else None
        rows = data.get("web", []) if isinstance(data, dict) else (data or [])
        pages, names = [], []
        for row in [x for x in rows if isinstance(x, dict)][:2]:
            md = str(row.get("markdown") or "")
            url = str(row.get("url") or "")
            if not url.startswith("https://"):
                continue
            pages.append({"title": str(row.get("title") or "")[:100], "url": url[:300],
                          "excerpt": excerpt(md, 200) or str(row.get("description") or "")[:200]})
            names += [n for n in place_names(md) if n.lower() not in (x.lower() for x in names)]
        hit = {"query": query, "pages": pages, "names": names[:10]}
        _CACHE[key] = (time.time(), hit)
    kit.found_names = list(hit["names"])  # type: ignore[index]
    kit.seen_urls |= {p["url"] for p in hit["pages"]}  # type: ignore[index]
    return hit  # type: ignore[return-value]


# ---------- addPlaces ----------

async def add_places(kit: Kit, names: list[str], kind: str, known: set[str], city: str = "") -> list[Candidate]:
    """Find each named place on the map near the city and return it as a candidate. Names already in the
    plan's list are skipped; anything over 25 km away is a different place with the same name."""
    out: list[Candidate] = []
    cat = KIND_CATEGORY.get(kind, "place")
    for raw in [str(n).strip() for n in (names or []) if str(n).strip()][:6]:
        if kit.adds_left <= 0:
            break
        if raw.lower() in known:
            continue
        kit.adds_left -= 1
        where = city if city and city.lower() in {c.lower() for c in kit.centres} else kit.city
        centre = next((v for k, v in kit.centres.items() if k.lower() == where.lower()), (kit.lat, kit.lon))
        r = await kit.http.get(NOMINATIM, params={"q": f"{raw}, {where}", "format": "jsonv2", "limit": 1},
                               headers={"User-Agent": USER_AGENT}, timeout=kit.timeout)
        rows = r.json() if r.status_code == 200 else []
        if not rows or not isinstance(rows[0], dict):
            continue
        try:
            lat, lon = float(rows[0]["lat"]), float(rows[0]["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if haversine_km(centre, (lat, lon)) > 25:
            continue
        category = "ghat" if raw.lower().endswith(" ghat") else cat
        cost, minutes, indoor = typical(category, kit.currency)
        out.append(Candidate(id="web-" + hashlib.sha1(raw.lower().encode()).hexdigest()[:8], name=raw[:80],
                             kind="food" if category in ("restaurant", "cafe") else "activity", category=category,
                             lat=lat, lon=lon, cost_pp=cost, duration_min=minutes, indoor=indoor,
                             source="web search + OpenStreetMap",
                             tags=([kind] if kind else []) + ([f"city:{where}"] if where != kit.city else []),
                             note="Found by a web search; check the hours before you go."))
        known.add(raw.lower())
        if kit.adds_left > 0:
            await asyncio.sleep(1.0)   # Nominatim's usage policy: one request a second
    return out


# ---------- findNearby ----------

FOOD_WORDS = {"food", "cafe", "cafes", "restaurant", "restaurants", "dinner", "lunch", "breakfast", "brunch", "dessert",
              "street food", "coffee", "bakery", "drinks", "nightlife", "pubs", "bars"}


async def find_nearby_many(kit: Kit, kinds: list[str], radius_km: float, vegetarian: bool,
                           known: set[str]) -> dict[str, list[Candidate]]:
    """One fresh OpenStreetMap search for several kinds of place at once, up to 15 km out, split by kind.
    One search, not one per kind: each search used to add its own cafe and restaurant lookups, so three kinds
    meant the same food queries three times over, and Nominatim asks for one call a second."""
    from app.tools import places
    from app.tools.planning import covers
    radius = int(max(2, min(float(radius_km or 8), kit.nearby_km)) * 1000)
    food_too = any(k in FOOD_WORDS for k in kinds)
    found = await places.osm_places(kit.lat, kit.lon, list(kinds), vegetarian, kit.currency, kit.http, radius,
                                    kit.timeout, food_too=food_too)
    return {k: [c for c in found if covers(c, k) and c.id not in known][:12] for k in kinds}


async def find_nearby(kit: Kit, kind: str, radius_km: float, vegetarian: bool, known: set[str]) -> list[Candidate]:
    """A fresh OpenStreetMap search for one kind of place, up to 15 km out."""
    return (await find_nearby_many(kit, [kind], radius_km, vegetarian, known))[kind]
