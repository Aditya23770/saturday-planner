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

# Typical fares: (base, per km) for a ride; walking under WALK_KM is free.
FARES = {"INR": (40, 18), "USD": (4, 2.2), "EUR": (4, 2.0), "GBP": (4, 2.0)}
WALK_KM = 1.2
DETOUR = 1.35


def canonical_city(name: str) -> str:
    low = name.strip().lower()
    for city, info in KNOWN_CITIES.items():
        if low == city.lower() or low in info["aliases"]:
            return city
    return re.sub(r"\s+", " ", name.strip()).title()


async def geocode(city: str, http: httpx.AsyncClient) -> dict | None:
    if city in KNOWN_CITIES:
        info = KNOWN_CITIES[city]
        return {"name": city, "lat": info["lat"], "lon": info["lon"], "source": "table"}
    response = await http.get(
        "https://nominatim.openstreetmap.org/search",
        params={"q": city, "format": "json", "limit": 1},
        headers={"User-Agent": USER_AGENT},
        timeout=6,
    )
    response.raise_for_status()
    from app.contracts import GeocodeRow, valid_rows
    rows = valid_rows(GeocodeRow, response.json(), "geocode")
    if not rows:
        return None
    return {"name": city, "lat": rows[0]["lat"], "lon": rows[0]["lon"], "source": "nominatim"}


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
