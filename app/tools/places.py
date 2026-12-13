"""Tools: find real places near the city centre.

get_activity_options and get_food_options both read OpenStreetMap through the Overpass API (free, no key)
in one round trip. If Overpass is slow or down, a small curated list takes over for cities that have one,
and the trace says so. Results are cached per warm serverless instance, since places rarely change.
"""

import asyncio
import json
import os
import math
import time
from pathlib import Path

import httpx

from app.contracts import Candidate, CuratedRow, NominatimRow, valid_rows
from app.tools.costs import typical
from app.tools.names import display_name, english_area, english_name
from app.tools.geo import USER_AGENT, haversine_km

# Public Overpass servers, raced: the first good answer wins. Mirrors that answered with HTML error pages
# (kumi.systems, private.coffee) were dropped. When Overpass is busy, Nominatim's search answers instead.
OVERPASS = ["https://overpass-api.de/api/interpreter", "https://maps.mail.ru/osm/tools/overpass/api/interpreter"]
OVERPASS_TIMEOUT = float(os.getenv("OVERPASS_TIMEOUT_S", "3.5"))
OVERPASS_COOLDOWN = float(os.getenv("OVERPASS_COOLDOWN_S", "180"))
_OVERPASS_DOWN_UNTIL = 0.0   # after a failure, skip Overpass until this time
NOMINATIM = "https://nominatim.openstreetmap.org/search"
# interest -> the OpenStreetMap tag Nominatim searches for ("[shop=books]" finds bookshops; plain words often don't)
NOMINATIM_TERMS = {"walks": "[leisure=park]", "art": "[tourism=museum]", "books": "[shop=books]",
                   "movies": "[amenity=cinema]", "theatre": "[amenity=theatre]", "music": "[amenity=pub]",
                   "history": "[historic=monument]", "shopping": "[amenity=marketplace]",
                   "games": "[leisure=amusement_arcade]", "comedy": "[amenity=theatre]",
                   "kids": "[leisure=playground]", "spiritual": "[amenity=place_of_worship]",
                   "beach": "[natural=beach]", "views": "[tourism=viewpoint]", "nightlife": "[amenity=bar]",
                   "wellness": "[leisure=spa]", "adventure": "[sport=climbing]"}
# what a stay of several days also looks for, so the days have more than parks and cafes to draw on
WIDE_INTERESTS = ("beach", "history", "spiritual", "art")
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
    "history": [('["historic"~"^(monument|fort|castle|palace|memorial|archaeological_site|ruins|city_gate)$"]["name"]',
                 "heritage", 25)],
    "spiritual": [('["amenity"="place_of_worship"]["name"]', "worship", 30), ('["name"~" Ghat$"]', "ghat", 15)],
    "beach": [('["natural"="beach"]["name"]', "beach", 12)],
    "views": [('["tourism"="viewpoint"]["name"]', "viewpoint", 15), ('["natural"="peak"]["name"]', "peak", 8)],
    "nightlife": [('["amenity"~"^(bar|pub|nightclub|biergarten)$"]["name"]', "pub", 25),
                  ('["live_music"="yes"]["name"]', "live_music_bar", 15)],
    "wellness": [('["leisure"="spa"]["name"]', "spa", 10), ('["shop"="massage"]["name"]', "spa", 10)],
    "adventure": [('["sport"~"^(climbing|scuba_diving|surfing|canoe|kayak|paragliding|free_flying|karting|rafting)$"]["name"]', "adventure", 12),
                  ('["shop"="scuba_diving"]["name"]', "adventure", 6), ('["leisure"="water_park"]["name"]', "water_park", 4),
                  ('["natural"="peak"]["name"]', "peak", 6)],
    "shopping": [('["amenity"="marketplace"]["name"]', "market", 15), ('["shop"="mall"]["name"]', "mall", 10)],
    "kids": [('["leisure"="playground"]["name"]', "playground", 15), ('["tourism"~"^(zoo|aquarium|theme_park)$"]["name"]', "zoo", 10),
             ('["leisure"="water_park"]["name"]', "water_park", 5)],
}
ADULTS_ONLY = {"pub", "live_music_bar"}
# the kind of place a stop is, so a show gets the time a show takes: a film runs over two hours with ads
MIN_MINUTES = {"adventure": 90, "cinema": 140, "theatre": 100, "comedy": 80, "music_venue": 90, "live_music_bar": 75, "event": 90,
               "beach": 45, "zoo": 75, "water_park": 120, "museum": 45}
CROWDED_CATEGORIES = {"mall", "market", "arcade", "cinema"}


def _query(lat: float, lon: float, radius: int, interests: list[str], vegetarian: bool,
           food_too: bool = True) -> tuple[str, list[str]]:
    parts, cats = [], []
    food = [('["amenity"="cafe"]["name"]', "cafe", 60), ('["amenity"="restaurant"]["name"]', "restaurant", 80)]
    if vegetarian:
        food.insert(0, ('["amenity"~"^(restaurant|cafe|fast_food)$"]["diet:vegetarian"~"^(yes|only)$"]', "veg_restaurant", 60))
    groups = list(food) if food_too else []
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
        "nightclub": "pub", "biergarten": "pub", "place_of_worship": "worship",
    }
    name = (tags.get("name:en") or tags.get("name") or "")
    if name.endswith(" Ghat") or name.endswith(" ghat"):
        return "ghat"
    if tags.get("natural") == "beach":
        return "beach"
    if tags.get("natural") == "peak":
        return "peak"
    if leisure == "spa" or tags.get("shop") == "massage":
        return "spa"
    if tags.get("shop") == "scuba_diving" or str(tags.get("sport", "")).split(";")[0] in (
            "climbing", "scuba_diving", "surfing", "canoe", "kayak", "paragliding", "free_flying", "karting", "rafting"):
        return "adventure"
    if amenity in mapping:
        return mapping[amenity]
    if tourism in ("museum", "gallery", "viewpoint"):
        return tourism
    if leisure in ("park", "garden"):
        return "garden" if leisure == "garden" else "park"
    if leisure == "amusement_arcade":
        return "arcade"
    if leisure in ("playground", "water_park"):
        return leisure
    if tourism in ("zoo", "aquarium", "theme_park"):
        return "zoo"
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
    if not (tags.get("name") or english_name(tags)):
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
    area = english_area(tags, "addr:suburb", "addr:neighbourhood", "addr:street")
    name = display_name(tags, cat, area)
    return Candidate(
        id=f"osm-{el.get('type', 'n')[0]}{el.get('id')}", name=name, kind="food" if cat in FOOD else "activity",
        category=cat, lat=lat, lon=lon, area=area[:50], cost_pp=cost, duration_min=minutes, indoor=indoor,
        crowded=cat in CROWDED_CATEGORIES, veg_friendly=veg if cat in FOOD else None,
        tags=[t for t in (tags.get("cuisine", "").split(";")[:2]) if t], source="OpenStreetMap",
        url=tags.get("website", "")[:200], hours=tags.get("opening_hours", "")[:160],
        step_free={"yes": True, "limited": True, "no": False}.get(tags.get("wheelchair", "")),
        best_time=default_best_time(cat, name),
    )


def default_best_time(category: str, name: str) -> str:
    """Views and open water are at their best around sunset; a name that says sunrise or sunset decides."""
    low = name.lower()
    if "sunrise" in low:
        return "sunrise"
    if "sunset" in low or category in ("viewpoint", "lake"):
        return "sunset"
    return ""


def _score(c: Candidate, centre: tuple[float, float], tag_count: int) -> float:
    dist = haversine_km(centre, (c.lat, c.lon)) if c.lat is not None else 8
    richness = min(tag_count, 15) / 15  # well-mapped places tend to be established ones
    return richness * 2 - dist * 0.25 + (0.5 if c.url else 0) + (0.4 if c.note else 0)


async def osm_places(lat: float, lon: float, interests: list[str], vegetarian: bool, currency: str,
                     http: httpx.AsyncClient, radius: int = 3500, timeout: float = 9, days: int = 1,
                     food_too: bool = True) -> list[Candidate]:
    """Places near a point. A stay of several days gets a wider mix (beach, history, temples, museums) and a
    longer list, so a later day isn't left with nothing new to see. food_too=False skips the cafes and restaurants
    every search otherwise adds, for a search that only wants one kind of place."""
    days = max(1, min(7, int(days or 1)))
    if days > 1:
        interests = list(dict.fromkeys(list(interests) + list(WIDE_INTERESTS)))
    query, _ = _query(lat, lon, radius, interests, vegetarian, food_too)
    key = f"{lat:.3f},{lon:.3f}|{days > 1}|{query}"
    cached = _CACHE.get(key)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        elements = cached[1]
    else:
        began = time.monotonic()
        try:
            elements = await _fetch_overpass(query, http, min(timeout, OVERPASS_TIMEOUT))
        except Exception:
            # Overpass is often at capacity: fall back to Nominatim's search, a few polite calls, stopping in
            # time to hand back what it found rather than being cut off with nothing
            elements = await _fetch_nominatim(lat, lon, radius, interests, vegetarian, http, wide=days > 1,
                                              until=began + timeout - 1.5, food_too=food_too)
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
        cap = (8 if c.kind == "food" else 5) * (1 if days == 1 else 2)
        if per_cat.get(c.category, 0) >= cap:
            continue
        per_cat[c.category] = per_cat.get(c.category, 0) + 1
        out.append(c)
    return out[:36 if days == 1 else min(72, 36 + 12 * (days - 1))]


async def _fetch_overpass(query: str, http: httpx.AsyncClient, timeout: float = 9) -> list[dict]:
    """Ask every public Overpass server at once and take the first good answer. After every server fails,
    Overpass is left alone for a few minutes, so later searches go straight to the fallback."""
    global _OVERPASS_DOWN_UNTIL
    if time.time() < _OVERPASS_DOWN_UNTIL:
        raise RuntimeError("Overpass was busy a moment ago; using the fallback.")
    timeout = min(timeout, OVERPASS_TIMEOUT)

    async def one(url: str) -> list[dict]:
        r = await http.post(url, data={"data": query}, headers={"User-Agent": USER_AGENT}, timeout=timeout)
        r.raise_for_status()
        if "json" not in r.headers.get("content-type", "json"):
            raise ValueError("not JSON")
        from app.contracts import OverpassElement, valid_rows
        body = r.json()
        return valid_rows(OverpassElement, body.get("elements", []) if isinstance(body, dict) else body, "overpass")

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
    if error is not None:
        _OVERPASS_DOWN_UNTIL = time.time() + OVERPASS_COOLDOWN
    raise error or RuntimeError("Overpass returned nothing.")


async def _fetch_nominatim(lat: float, lon: float, radius: int, interests: list[str], vegetarian: bool,
                           http: httpx.AsyncClient, wide: bool = False, until: float | None = None,
                           food_too: bool = True) -> list[dict]:
    """Search a box around the point for each kind of place, one call a second as Nominatim asks.
    Rows come back shaped like Overpass elements, so the rest of the tool reads them the same way."""
    # what they asked for first, then food; the vegetarian check happens later on the tags
    # a search with no food padding has room for more of the kinds asked for
    terms = [NOMINATIM_TERMS[i] for i in interests if i in NOMINATIM_TERMS][:5 if wide else 2 if food_too else 4] \
        or ["[leisure=park]", "[tourism=museum]"]
    terms = list(dict.fromkeys(terms + (["[amenity=restaurant]", "[amenity=cafe]"] if food_too else [])))[:7 if wide else 4]
    d_lat, d_lon = radius / 111_000, radius / (111_000 * max(0.2, abs(math.cos(math.radians(lat)))))
    box = f"{lon - d_lon},{lat + d_lat},{lon + d_lon},{lat - d_lat}"
    out: list[dict] = []
    for i, term in enumerate(terms):
        if until is not None and time.monotonic() + (1.05 if i else 0) + 1.0 > until:
            break   # out of time: keep what the earlier searches found
        if i:
            await asyncio.sleep(1.05)
        wait = 3.0 if until is None else max(1.0, min(3.0, until - time.monotonic()))
        try:
            r = await http.get(NOMINATIM, headers={"User-Agent": USER_AGENT}, timeout=wait, params={
                "q": term, "format": "jsonv2", "limit": 30, "bounded": 1, "viewbox": box,
                "extratags": 1, "addressdetails": 1, "namedetails": 1, "accept-language": "en"})
            r.raise_for_status()
            rows = valid_rows(NominatimRow, r.json(), "nominatim")
        except Exception:
            continue
        for row in rows:
            tags = {k: v for k, v in (row.get("extratags") or {}).items() if isinstance(v, str)}
            tags[row.get("category", "amenity")] = row.get("type", "")
            # with accept-language=en, "name" is the English one where it exists; namedetails keeps the local
            # name and the English one apart, so the plan can show both
            details = {k: v for k, v in (row.get("namedetails") or {}).items() if isinstance(v, str)}
            tags.update(details)
            tags["name"] = details.get("name") or row.get("name") or ""
            addr = row.get("address") or {}
            tags.setdefault("addr:suburb", addr.get("suburb") or addr.get("neighbourhood") or "")
            out.append({"type": row.get("osm_type", "node"), "id": row.get("osm_id"),
                        "lat": row["lat"], "lon": row["lon"], "tags": tags})
    if not out:
        raise RuntimeError("Nominatim returned nothing.")
    return out


def curated_places(city: str, currency: str) -> list[Candidate]:
    try:
        data = json.loads(CURATED_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    rows = valid_rows(CuratedRow, data.get(city, []) if isinstance(data, dict) else [], "curated")
    out = []
    for row in rows:
        cost, minutes, indoor = typical(row["category"], currency)
        row = {k: v for k, v in row.items() if v is not None}
        out.append(Candidate(
            id=row["id"], name=row["name"], kind="food" if row["category"] in FOOD else "activity",
            category=row["category"], lat=row.get("lat"), lon=row.get("lon"), area=row.get("area", ""),
            cost_pp=row.get("cost", cost), duration_min=row.get("minutes", minutes), indoor=row.get("indoor", indoor),
            crowded=row.get("crowded", False), veg_friendly=row.get("veg"), source="curated list",
            note=row.get("note", ""), tags=row.get("tags", []),
            speciality=row.get("speciality", ""), best_time=row.get("best_time") or default_best_time(row["category"], row["name"]),
        ))
    return out
