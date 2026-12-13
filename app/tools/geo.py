"""City lookup and travel estimates.

Common cities come from a table (instant, no network). Anything else goes to OpenStreetMap's Nominatim.
Travel time and fare are estimates from straight-line distance, a detour factor and a typical city speed,
because a routing API would add a key and a second of latency per leg for little extra accuracy.
"""

import math
import re
from urllib.parse import quote_plus

import httpx

USER_AGENT = "saunter-planner/0.2 (personal project)"

KNOWN_CITIES: dict[str, dict] = {
    "Bangalore": {"lat": 12.9716, "lon": 77.5946, "aliases": ["bangalore", "bengaluru", "blr"], "currency": "INR",
                  "speed_kmh": 14, "utc_offset": 5.5},
    "Mumbai": {"lat": 19.0760, "lon": 72.8777, "aliases": ["mumbai", "bombay"], "currency": "INR",
               "speed_kmh": 15, "utc_offset": 5.5},
    "Delhi": {"lat": 28.6139, "lon": 77.2090, "aliases": ["delhi", "new delhi", "ncr"], "currency": "INR",
              "speed_kmh": 18, "utc_offset": 5.5},
    "Hyderabad": {"lat": 17.3850, "lon": 78.4867, "aliases": ["hyderabad"], "currency": "INR",
                  "speed_kmh": 18, "utc_offset": 5.5},
    "Chennai": {"lat": 13.0827, "lon": 80.2707, "aliases": ["chennai", "madras"], "currency": "INR",
                "speed_kmh": 17, "utc_offset": 5.5},
    "Pune": {"lat": 18.5204, "lon": 73.8567, "aliases": ["pune"], "currency": "INR", "speed_kmh": 18, "utc_offset": 5.5},
    "Kolkata": {"lat": 22.5726, "lon": 88.3639, "aliases": ["kolkata", "calcutta"], "currency": "INR",
                "speed_kmh": 16, "utc_offset": 5.5},
    "Gurugram": {"lat": 28.4595, "lon": 77.0266, "aliases": ["gurugram", "gurgaon"], "currency": "INR",
                 "speed_kmh": 20, "utc_offset": 5.5},
    "Goa": {"lat": 15.4909, "lon": 73.8278, "aliases": ["goa", "panaji", "panjim"], "currency": "INR",
            "speed_kmh": 25, "utc_offset": 5.5},
    "San Francisco": {"lat": 37.7749, "lon": -122.4194, "aliases": ["san francisco", "sf"], "currency": "USD",
                      "speed_kmh": 20, "utc_offset": -8},
    "New York": {"lat": 40.7128, "lon": -74.0060, "aliases": ["new york", "nyc", "manhattan"], "currency": "USD",
                 "speed_kmh": 16, "utc_offset": -5},
    "London": {"lat": 51.5072, "lon": -0.1276, "aliases": ["london"], "currency": "GBP", "speed_kmh": 16, "utc_offset": 0},
}

# Places people travel to that are not home cities here: found without a network call, and tagged with their
# country so a trip there is priced as international. Planning still searches the map around them.
TRAVEL_HUBS: dict[str, dict] = {
    "Kuala Lumpur": {"lat": 3.1390, "lon": 101.6869, "country": "Malaysia", "aliases": ["kuala lumpur", "kl"]},
    "Bangkok": {"lat": 13.7563, "lon": 100.5018, "country": "Thailand", "aliases": ["bangkok"]},
    "Singapore": {"lat": 1.2903, "lon": 103.8520, "country": "Singapore", "aliases": ["singapore"]},
    "Dubai": {"lat": 25.2048, "lon": 55.2708, "country": "UAE", "aliases": ["dubai"]},
    "Bali": {"lat": -8.6500, "lon": 115.2167, "country": "Indonesia", "aliases": ["bali", "denpasar"]},
    "Colombo": {"lat": 6.9271, "lon": 79.8612, "country": "Sri Lanka", "aliases": ["colombo"]},
    "Kathmandu": {"lat": 27.7172, "lon": 85.3240, "country": "Nepal", "aliases": ["kathmandu"]},
    "Male": {"lat": 4.1755, "lon": 73.5093, "country": "Maldives", "aliases": ["male", "malé"]},
    "Tokyo": {"lat": 35.6762, "lon": 139.6503, "country": "Japan", "aliases": ["tokyo"]},
    "Paris": {"lat": 48.8566, "lon": 2.3522, "country": "France", "aliases": ["paris"]},
    "Hanoi": {"lat": 21.0278, "lon": 105.8342, "country": "Vietnam", "aliases": ["hanoi"]},
    "Phuket": {"lat": 7.8804, "lon": 98.3923, "country": "Thailand", "aliases": ["phuket"]},
    "Jaipur": {"lat": 26.9124, "lon": 75.7873, "country": "India", "aliases": ["jaipur"]},
    "Udaipur": {"lat": 24.5854, "lon": 73.7125, "country": "India", "aliases": ["udaipur"]},
    "Manali": {"lat": 32.2432, "lon": 77.1892, "country": "India", "aliases": ["manali"]},
    "Varanasi": {"lat": 25.3176, "lon": 82.9739, "country": "India", "aliases": ["varanasi", "banaras"]},
    "Kochi": {"lat": 9.9312, "lon": 76.2673, "country": "India", "aliases": ["kochi", "cochin"]},
    "Mysore": {"lat": 12.2958, "lon": 76.6394, "country": "India", "aliases": ["mysore", "mysuru"]},
    "Pondicherry": {"lat": 11.9416, "lon": 79.8083, "country": "India", "aliases": ["pondicherry", "puducherry"]},
}

# A country is not a place to search: a trip there starts in its main city, and the plan says so.
COUNTRY_HUBS: dict[str, str] = {
    "malaysia": "Kuala Lumpur", "thailand": "Bangkok", "singapore": "Singapore", "uae": "Dubai",
    "united arab emirates": "Dubai", "emirates": "Dubai", "indonesia": "Bali", "sri lanka": "Colombo",
    "nepal": "Kathmandu", "maldives": "Male", "japan": "Tokyo", "france": "Paris", "vietnam": "Hanoi",
    "uk": "London", "united kingdom": "London", "england": "London", "britain": "London",
    "usa": "New York", "united states": "New York", "america": "New York",
}


def country_hub(name: str) -> str:
    """The main city to start a trip to a country in, or "" when the name is not a country we know."""
    return COUNTRY_HUBS.get(re.sub(r"\s+", " ", (name or "").strip().lower()), "")


def country_of(city: str) -> str:
    if city in KNOWN_CITIES:
        return {"INR": "India", "USD": "USA", "GBP": "UK"}.get(KNOWN_CITIES[city].get("currency", ""), "")
    return TRAVEL_HUBS.get(city, {}).get("country", "")


# Typical fares: (base, per km) for a ride; walking under WALK_KM is free.
FARES = {"INR": (40, 18), "USD": (4, 2.2), "EUR": (4, 2.0), "GBP": (4, 2.0)}
WALK_KM = 1.2
DETOUR = 1.35


def canonical_city(name: str) -> str:
    low = name.strip().lower()
    for city, info in KNOWN_CITIES.items():
        if low == city.lower() or low in info["aliases"]:
            return city
    for city, info in TRAVEL_HUBS.items():
        if low == city.lower() or low in info["aliases"]:
            return city
    return re.sub(r"\s+", " ", name.strip()).title()


class MapBusy(Exception):
    """Every map lookup service refused or failed, so the place may well exist: say the map is busy."""


def _getaway(name: str) -> dict | None:
    """A town on our own getaways list (Ooty, Coorg, ...), found by name with no lookup at all."""
    from app.tools.getaways import _load
    key = name.strip().lower()
    for rows in _load().values():
        for row in rows:
            if str(row.get("name", "")).strip().lower() == key and row.get("lat") is not None:
                return {"name": row["name"], "lat": row["lat"], "lon": row["lon"], "source": "table"}
    return None


async def _open_meteo(name: str, http: httpx.AsyncClient) -> dict | None:
    """The second lookup: Open-Meteo's free place search, used when OpenStreetMap's refuses or finds nothing.
    It takes a plain place name, so "Area, City" is searched by its first part (callers check the distance)."""
    query = name.split(",")[0].strip()
    response = await http.get("https://geocoding-api.open-meteo.com/v1/search",
                              params={"name": query, "count": 1, "format": "json"},
                              headers={"User-Agent": USER_AGENT}, timeout=6)
    response.raise_for_status()
    rows = (response.json() or {}).get("results") or []
    if not rows or rows[0].get("latitude") is None:
        return None
    return {"name": name, "lat": float(rows[0]["latitude"]), "lon": float(rows[0]["longitude"]), "source": "open-meteo"}


async def geocode(city: str, http: httpx.AsyncClient) -> dict | None:
    """Where a place is: our own tables first, then OpenStreetMap (Nominatim), then Open-Meteo.
    None when the place was not found; MapBusy when no lookup service answered at all."""
    if city in KNOWN_CITIES:
        info = KNOWN_CITIES[city]
        return {"name": city, "lat": info["lat"], "lon": info["lon"], "source": "table"}
    if city in TRAVEL_HUBS:
        info = TRAVEL_HUBS[city]
        return {"name": city, "lat": info["lat"], "lon": info["lon"], "source": "table"}
    if (known := _getaway(city)) is not None:
        return known
    failed = None
    try:
        response = await http.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": city, "format": "json", "limit": 1},
            headers={"User-Agent": USER_AGENT},
            timeout=6,
        )
        response.raise_for_status()   # a 429 or 629 means the free server is limiting us, not that the place is unknown
        from app.contracts import GeocodeRow, valid_rows
        rows = valid_rows(GeocodeRow, response.json(), "geocode")
        if rows:
            return {"name": city, "lat": rows[0]["lat"], "lon": rows[0]["lon"], "source": "nominatim"}
    except Exception as exc:
        failed = exc
    try:
        return await _open_meteo(city, http)
    except Exception as exc:
        if failed is not None:
            raise MapBusy(f"no map lookup answered for {city!r}") from exc
        return None


def haversine_km(a: tuple[float, float], b: tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def leg(a: tuple[float, float] | None, b: tuple[float, float] | None, city: str, currency: str) -> tuple[int, float, str]:
    """Minutes, fare and mode for one hop. Unknown positions assume a typical 25 minute ride."""
    base, per_km = FARES.get(currency, FARES["INR"])
    if not a or not b or a[0] is None or b[0] is None:
        return 25, round(base + per_km * 5), "ride"
    km = haversine_km(a, b) * DETOUR
    if km <= WALK_KM:
        return max(5, round(km / 4.5 * 60)), 0, "walk"
    speed = KNOWN_CITIES.get(city, {}).get("speed_kmh", 20)
    minutes = round(km / speed * 60) + 5  # + waiting for the ride
    return minutes, round(base + per_km * km), "ride"


def map_link(name: str, lat: float | None, lon: float | None, city: str) -> str:
    """A Google Maps search for the place by name near its coordinates, so the pin lands on the right spot."""
    query = f"{name}, {city}" if lat is None or lon is None else f"{name} @{lat:.5f},{lon:.5f}"
    if lat is not None and lon is not None:
        return f"https://www.google.com/maps/search/?api=1&query={lat:.5f}%2C{lon:.5f}"
    return f"https://www.google.com/maps/search/?api=1&query={quote_plus(query)}"


def nearest_city(lat: float, lon: float, max_km: float = 60) -> str | None:
    """The known city closest to a point, in code (no API), if one is within max_km."""
    best = min(KNOWN_CITIES, key=lambda n: haversine_km((lat, lon), (KNOWN_CITIES[n]["lat"], KNOWN_CITIES[n]["lon"])))
    far = haversine_km((lat, lon), (KNOWN_CITIES[best]["lat"], KNOWN_CITIES[best]["lon"]))
    return best if far <= max_km else None
