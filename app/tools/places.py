"""Tools: find real places near the city centre.

get_activity_options and get_food_options both read OpenStreetMap through the Overpass API (free, no key)
in one round trip. If Overpass is slow or down, a small curated list takes over for cities that have one,
and the trace says so. Results are cached per warm serverless instance, since places rarely change.
"""

import asyncio
import json
import time
from pathlib import Path

import httpx

from app.schemas import Candidate
from app.tools.costs import typical
from app.tools.geo import USER_AGENT, haversine_km

# Public Overpass servers, raced: the first good answer wins. overpass.kumi.systems was dropped after it
# started returning an HTML page instead of JSON.
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://overpass.private.coffee/api/interpreter",
            "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
CURATED_PATH = Path(__file__).resolve().parent.parent / "data" / "curated.json"
_CACHE: dict[str, tuple[float, list[dict]]] = {}
CACHE_SECONDS = 6 * 3600

# interest -> list of (overpass filter, our category, limit)
ACTIVITY_QUERIES = {
    "walks": [('["leisure"~"^(park|garden)$"]["name"]', "park", 40), ('["tourism"="viewpoint"]["name"]', "viewpoint", 10),
              ('["natural"="water"]["water"="lake"]["name"]', "lake", 10)],
    "music": [('["amenity"="music_venue"]["name"]', "music_venue", 25), ('["live_music"="yes"]["name"]', "live_music_bar", 25)],
    "art": [('["tourism"="museum"]["name"]', "museum", 25), ('["tourism"="gallery"]["name"]', "gallery", 20),
            ('["amenity"="arts_centre"]["name"]', "arts_centre", 15)],
    "books": [('["shop"="books"]["name"]', "bookshop", 25), ('["amenity"="library"]["name"]', "library", 10)],
    "movies": [('["amenity"="cinema"]["name"]', "cinema", 20)],
    "theatre": [('["amenity"="theatre"]["name"]', "theatre", 20)],
    "comedy": [('["amenity"~"^(theatre|arts_centre)$"]["name"]', "comedy", 10)],
    "games": [('["leisure"="amusement_arcade"]["name"]', "arcade", 10), ('["shop"="games"]["name"]', "board_games", 10)],
    "history": [('["historic"~"^(monument|fort|castle|palace|memorial)$"]["name"]', "heritage", 25)],
    "shopping": [('["amenity"="marketplace"]["name"]', "market", 15), ('["shop"="mall"]["name"]', "mall", 10)],
}
CROWDED_CATEGORIES = {"mall", "market", "arcade", "cinema"}


def _query(lat: float, lon: float, radius: int, interests: list[str], vegetarian: bool) -> tuple[str, list[str]]:
    parts, cats = [], []
    food = [('["amenity"="cafe"]["name"]', "cafe", 60), ('["amenity"="restaurant"]["name"]', "restaurant", 80)]
    if vegetarian:
        food.insert(0, ('["amenity"~"^(restaurant|cafe|fast_food)$"]["diet:vegetarian"~"^(yes|only)$"]', "veg_restaurant", 60))
    groups = list(food)
    for interest in interests:
        groups += ACTIVITY_QUERIES.get(interest, [])
    if not any(i in ACTIVITY_QUERIES for i in interests):
        groups += ACTIVITY_QUERIES["walks"][:1] + ACTIVITY_QUERIES["art"][:1]
    seen = set()
    for i, (flt, cat, limit) in enumerate(groups):
        if flt in seen:
            continue
        seen.add(flt)
        parts.append(f'nw{flt}(around:{radius},{lat},{lon});out center {min(limit, 30)};')
        cats.append(cat)
    return "[out:json][timeout:8];" + "".join(parts), cats


def _category(tags: dict) -> str:
    amenity, tourism, leisure = tags.get("amenity"), tags.get("tourism"), tags.get("leisure")
    if tags.get("diet:vegetarian") in ("yes", "only") and amenity in ("restaurant", "fast_food"):
        return "veg_restaurant"
    if tags.get("live_music") == "yes" and amenity in ("bar", "pub", "restaurant", "cafe"):
        return "live_music_bar"
    mapping = {
        "cafe": "cafe", "restaurant": "restaurant", "fast_food": "fast_food", "ice_cream": "ice_cream",
        "music_venue": "music_venue", "arts_centre": "arts_centre", "cinema": "cinema", "theatre": "theatre",
        "library": "library", "marketplace": "market", "food_court": "food_court", "pub": "pub", "bar": "pub",
    }
    if amenity in mapping:
        return mapping[amenity]
    if tourism in ("museum", "gallery", "viewpoint"):
        return tourism
    if leisure in ("park", "garden"):
        return "garden" if leisure == "garden" else "park"
    if leisure == "amusement_arcade":
        return "arcade"
    if tags.get("natural") == "water":
        return "lake"
    if tags.get("shop") == "books":
        return "bookshop"
    if tags.get("shop") == "mall":
        return "mall"
    if tags.get("shop") == "games":
        return "board_games"
    if tags.get("historic"):
        return "heritage"
    return "place"


FOOD = {"cafe", "restaurant", "veg_restaurant", "fast_food", "ice_cream", "bakery", "food_court", "pub"}


def _to_candidate(el: dict, currency: str) -> Candidate | None:
    tags = el.get("tags") or {}
    name = tags.get("name:en") or tags.get("name")
    if not name:
        return None
    lat = el.get("lat") or (el.get("center") or {}).get("lat")
    lon = el.get("lon") or (el.get("center") or {}).get("lon")
    cat = _category(tags)
    cost, minutes, indoor = typical(cat, currency)
    veg = None
    if tags.get("diet:vegetarian") in ("yes", "only"):
        veg = True
    elif tags.get("diet:vegetarian") == "no":
        veg = False
    elif cat in ("cafe", "bakery", "ice_cream"):
        veg = True  # these almost always have vegetarian options
    if tags.get("fee") == "no":
        cost = 0
    area = tags.get("addr:suburb") or tags.get("addr:neighbourhood") or tags.get("addr:street") or ""
    note = f"Hours on OpenStreetMap: {tags['opening_hours']}" if tags.get("opening_hours") else ""
    return Candidate(
        id=f"osm-{el.get('type', 'n')[0]}{el.get('id')}", name=name[:80], kind="food" if cat in FOOD else "activity",
        category=cat, lat=lat, lon=lon, area=area[:50], cost_pp=cost, duration_min=minutes, indoor=indoor,
        crowded=cat in CROWDED_CATEGORIES, veg_friendly=veg if cat in FOOD else None,
        tags=[t for t in (tags.get("cuisine", "").split(";")[:2]) if t], source="OpenStreetMap",
        url=tags.get("website", "")[:200], note=note,
    )


def _score(c: Candidate, centre: tuple[float, float], tag_count: int) -> float:
    dist = haversine_km(centre, (c.lat, c.lon)) if c.lat is not None else 8
    richness = min(tag_count, 15) / 15  # well-mapped places tend to be established ones
    return richness * 2 - dist * 0.25 + (0.5 if c.url else 0) + (0.4 if c.note else 0)


async def osm_places(lat: float, lon: float, interests: list[str], vegetarian: bool, currency: str,
                     http: httpx.AsyncClient, radius: int = 3500, timeout: float = 9) -> list[Candidate]:
    query, _ = _query(lat, lon, radius, interests, vegetarian)
    key = f"{lat:.3f},{lon:.3f}|{query}"
    cached = _CACHE.get(key)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        elements = cached[1]
    else:
        elements = await _fetch_overpass(query, http, timeout)
        _CACHE[key] = (time.time(), elements)
    centre = (lat, lon)
    best: dict[str, tuple[float, Candidate]] = {}
    for el in elements:
        c = _to_candidate(el, currency)
        if c is None or c.lat is None:
            continue
        score = _score(c, centre, len(el.get("tags") or {}))
        dup = c.name.lower()
        if dup not in best or best[dup][0] < score:
            best[dup] = (score, c)
    ranked = sorted(best.values(), key=lambda x: -x[0])
    # keep a balanced, short list: the model reads all of it, so fewer rows means faster, cheaper calls
    out, per_cat = [], {}
    for _, c in ranked:
        cap = 8 if c.kind == "food" else 5
        if per_cat.get(c.category, 0) >= cap:
            continue
        per_cat[c.category] = per_cat.get(c.category, 0) + 1
        out.append(c)
    return out[:36]


async def _fetch_overpass(query: str, http: httpx.AsyncClient, timeout: float = 9) -> list[dict]:
    """Ask every public Overpass server at once and take the first good answer."""
    async def one(url: str) -> list[dict]:
        r = await http.post(url, data={"data": query}, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        r.raise_for_status()
        if "json" not in r.headers.get("content-type", "json"):
            raise ValueError("not JSON")
        return r.json().get("elements", [])

    tasks = [asyncio.create_task(one(u)) for u in OVERPASS]
    error: Exception | None = None
    try:
        for done in asyncio.as_completed(tasks):
            try:
                elements = await done
                if elements:
                    return elements
            except Exception as exc:  # one mirror failing is fine
                error = exc
    finally:
        for t in tasks:
            t.cancel()
    raise error or RuntimeError("Overpass returned nothing.")


def curated_places(city: str, currency: str) -> list[Candidate]:
    try:
        data = json.loads(CURATED_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = data.get(city, [])
    out = []
    for row in rows:
        cost, minutes, indoor = typical(row["category"], currency)
        out.append(Candidate(
            id=row["id"], name=row["name"], kind="food" if row["category"] in FOOD else "activity",
            category=row["category"], lat=row.get("lat"), lon=row.get("lon"), area=row.get("area", ""),
            cost_pp=row.get("cost", cost), duration_min=row.get("minutes", minutes), indoor=row.get("indoor", indoor),
            crowded=row.get("crowded", False), veg_friendly=row.get("veg"), source="curated list",
            note=row.get("note", ""), tags=row.get("tags", []),
        ))
    return out
