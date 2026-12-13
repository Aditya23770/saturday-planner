"""Getting there and where to stay, for a trip away from home (another city, another country).

getTravelOptions compares the ways to get from the home city to the destination by distance: road under about
250 km, the train for a longer domestic trip, and a flight past that. There is no free live fare source, so a
fare is a typical range worked out from the distance, labelled as an estimate. One web search can replace it
with fares seen on the web when the plan still has its search.

getStays finds hotels, hostels and guesthouses on OpenStreetMap near the middle of the day's stops, so each
day starts and ends close to where it happens, and prices them by the budget per night.
"""

import math
import re

import httpx

from app.contracts import JourneyInfo, StayInfo, TravelOption
from app.tools.geo import USER_AGENT, country_of, haversine_km
from app.tools.names import display_name, english_area

# typical one-way fares per person: (base, per km), in the trip's currency
FARE = {
    "INR": {"flight": (2200, 3.6), "train": (250, 1.1), "bus": (200, 1.4), "car": (0, 13.0)},
    "USD": {"flight": (60, 0.11), "train": (20, 0.15), "bus": (10, 0.08), "car": (0, 0.35)},
}
RATE = {"USD": 1.0, "EUR": 0.92, "GBP": 0.8, "INR": 1.0}
# a night's stay for one room (two people), by kind of place and budget tier
STAY_NIGHT = {"INR": {"hostel": 900, "guest_house": 2200, "hotel": 4500, "apartment": 3800},
              "USD": {"hostel": 35, "guest_house": 75, "hotel": 140, "apartment": 120}}


# what a night costs at the destination against an Indian metro (1.0), from typical published rates
STAY_INDEX = {"Goa": 1.0, "Jaipur": 0.8, "Udaipur": 0.9, "Manali": 0.8, "Varanasi": 0.7, "Kochi": 0.8,
              "Mysore": 0.7, "Pondicherry": 0.9, "Kuala Lumpur": 0.8, "Bangkok": 0.8, "Phuket": 0.9, "Bali": 0.8,
              "Hanoi": 0.6, "Colombo": 0.8, "Kathmandu": 0.6, "Singapore": 2.2, "Dubai": 1.8, "Male": 2.5,
              "Tokyo": 2.0, "Paris": 2.6, "London": 2.8, "New York": 3.0, "San Francisco": 3.0}


def _fare(mode: str, km: float, currency: str) -> tuple[float, float]:
    table = FARE["INR"] if currency == "INR" else FARE["USD"]
    base, per = table[mode]
    rate = 1.0 if currency == "INR" else RATE.get(currency, 1.0)
    # long flights cost less per km past 1,500 km (published fares: Bangalore to Kuala Lumpur is 16-22k return)
    mid = (base + per * min(km, 1500) + per * 0.5 * max(0.0, km - 1500)) * rate if mode == "flight" \
        else (base + per * km) * rate
    return round(mid * 0.75, -1 if currency == "INR" else 0), round(mid * 1.4, -1 if currency == "INR" else 0)


def _main_minutes(mode: str, km: float) -> int:
    """Time on the main journey itself, hub to hub."""
    if mode == "flight":    # in the air at about 750 km/h, plus taxi and climb
        return int(km / 750 * 60 + 35)
    if mode == "train":
        return int(km / 60 * 60)
    if mode == "bus":
        return int(km / 45 * 60)
    return int(km / 55 * 60)


# time at the hub before leaving and after arriving: checks, boarding, bags
HUB_WAIT = {"flight": (100, 30), "train": (20, 10), "bus": (15, 5), "car": (0, 0)}
HUB_FOR = {"flight": "airport", "train": "station", "bus": "bus"}
MAX_ACCESS_KM = {"airport": 150, "station": 60, "bus": 40}


def _hub_query(lat: float, lon: float) -> str:
    return ("[out:json][timeout:8];("
            f"nwr[aeroway=aerodrome][iata](around:150000,{lat},{lon});"
            f"nwr[railway=station][name][station!~\"^(subway|light_rail|monorail)$\"](around:40000,{lat},{lon});"
            f"nwr[amenity=bus_station][name](around:30000,{lat},{lon});"
            ");out center tags 80;")


def nearest_hubs(elements: list[dict], at: tuple[float, float]) -> dict:
    """The nearest airport (one with an IATA code, so it has scheduled flights), railway station and bus stand."""
    best: dict[str, tuple[float, dict]] = {}
    for el in elements:
        tags = el.get("tags") or {}
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if lat is None or lon is None:
            continue
        kind = ("airport" if tags.get("aeroway") == "aerodrome" and tags.get("iata") else
                "station" if tags.get("railway") == "station" else
                "bus" if tags.get("amenity") == "bus_station" else "")
        if not kind:
            continue
        if kind == "airport" and tags.get("aerodrome:type") in ("military", "private"):
            continue
        km = haversine_km(at, (float(lat), float(lon)))
        name = tags.get("name:en") or tags.get("name") or tags.get("iata", "")
        if kind == "airport" and tags.get("iata"):
            name = f"{name} ({tags['iata']})"
        if kind not in best or km < best[kind][0]:
            best[kind] = (km, {"name": str(name)[:80], "lat": float(lat), "lon": float(lon), "km": round(km, 1)})
    return {k: v[1] for k, v in best.items()}


async def find_hubs(at: tuple[float, float], http: httpx.AsyncClient, timeout: float = 6) -> dict:
    from app.tools.places import _fetch_overpass
    try:
        return nearest_hubs(await _fetch_overpass(_hub_query(at[0], at[1]), http, timeout), at)
    except Exception:
        return {}


def _access(km: float) -> int:
    """Minutes by cab to or from a hub: slow city traffic near the centre, faster further out."""
    return int(15 + km * (2.4 if km < 15 else 1.4))


def domestic(origin: str, dest: str) -> bool:
    a, b = country_of(origin), country_of(dest)
    if a and b:
        return a == b
    return True


def options(origin: str, dest: str, a: tuple[float, float], b: tuple[float, float], currency: str,
            people: int, hubs_from: dict | None = None, hubs_to: dict | None = None,
            prefer: str = "", budget: float = 0) -> JourneyInfo:
    """Every sensible way to get there, door to door: to the nearest airport, station or bus stand, the main
    journey, then on from the far hub. The best comes first. Pure arithmetic: nothing is booked or looked up."""
    hubs_from, hubs_to = hubs_from or {}, hubs_to or {}
    km = haversine_km(a, b) * 1.2          # roads and routes are longer than the straight line
    home = domestic(origin, dest)
    modes = []
    if km <= 700:
        modes.append("car")
    if home and 120 <= km <= 2000:
        modes.append("train")
    if home and km <= 900:
        modes.append("bus")
    if km >= 300 or not home:
        modes.append("flight")
    group = max(1, people)
    rows, skipped = [], []
    for m in modes or ["car"]:
        low, high = _fare(m, km, currency)
        first = last = 0
        from_hub = to_hub = ""
        if m in HUB_FOR:
            hub = HUB_FOR[m]
            h1, h2 = hubs_from.get(hub), hubs_to.get(hub)
            if hubs_from and hubs_to and (not h1 or not h2):
                skipped.append(f"no {'airport' if hub == 'airport' else 'railway station' if hub == 'station' else 'bus stand'}"
                               f" near {'you' if not h1 else dest}")
                continue
            if h1 and h1["km"] > MAX_ACCESS_KM[hub] or h2 and h2["km"] > MAX_ACCESS_KM[hub]:
                skipped.append(f"the nearest {hub} is too far away")
                continue
            first = _access(h1["km"]) if h1 else 40
            last = _access(h2["km"]) if h2 else 40
            from_hub, to_hub = (h1 or {}).get("name", ""), (h2 or {}).get("name", "")
            access_fare = (first + last) * (12 if currency == "INR" else 0.6 * RATE.get(currency, 1.0))
            low, high = low + access_fare / group, high + access_fare / group
        if m == "car":    # one car for up to four people, priced for the group
            cars = math.ceil(group / 4)
            low, high = low * cars / group, high * cars / group
        before, after = HUB_WAIT[m]
        main = _main_minutes(m, km)
        rows.append(TravelOption(mode=m, minutes=first + before + main + after + last, main_minutes=main,
                                 to_hub_minutes=first, from_hub_minutes=last, from_hub=from_hub, to_hub=to_hub,
                                 fare_low=round(low), fare_high=round(high)))
    if not rows:
        low, high = _fare("car", km, currency)
        rows.append(TravelOption(mode="car", minutes=_main_minutes("car", km), main_minutes=_main_minutes("car", km),
                                 fare_low=round(low), fare_high=round(high)))

    # best: the fastest door to door, unless another is at most 90 minutes slower and well under half the fare,
    # or the fastest means an overnight-length day on the road
    rows.sort(key=lambda r: r.minutes)
    best = rows[0]
    for r in rows[1:]:
        if r.minutes - best.minutes <= 90 and r.fare_high < best.fare_low * 0.55:
            best = r
    budget_note = ""
    if budget and not prefer:
        # getting there should leave most of the money for the trip: past 35% of the budget, the cheapest way
        # that takes at most a day on the road wins
        def round_trip(r: TravelOption) -> float:
            return (r.fare_low + r.fare_high) * group
        if round_trip(best) > budget * 0.35:
            cheaper = min((r for r in rows if r.minutes <= 24 * 60), key=round_trip, default=best)
            if round_trip(cheaper) < round_trip(best) * 0.8:
                budget_note = (f"{NAMES.get(cheaper.mode, cheaper.mode).capitalize()} is slower, but it leaves more of "
                               f"the budget for the trip itself.")
                best = cheaper
    chosen = next((r for r in rows if r.mode == prefer), None)
    if prefer and chosen is None:
        skipped.insert(0, f"{NAMES.get(prefer, prefer)} isn't a sensible way to make this trip")
    best = chosen or best
    rows.remove(best)
    why = budget_note or _why(best, rows, skipped, chosen is not None)
    return JourneyInfo(origin=origin, destination=dest, km=int(km), mode=best.mode, minutes=best.minutes,
                       main_minutes=best.main_minutes, to_hub_minutes=best.to_hub_minutes,
                       from_hub_minutes=best.from_hub_minutes, from_hub=best.from_hub, to_hub=best.to_hub,
                       fare_low=best.fare_low, fare_high=best.fare_high,
                       round_trip_total=round((best.fare_low + best.fare_high) / 2 * 2 * group, -1),
                       source="estimate", international=not home, others=rows[:2], why=why,
                       note="Typical fares worked out from the distance; check live prices before you book.")


NAMES = {"flight": "flying", "train": "the train", "bus": "the bus", "car": "driving"}


def _why(best: TravelOption, others: list[TravelOption], skipped: list[str], chosen: bool = False) -> str:
    def hrs(m: int) -> str:
        h, mm = divmod(int(m), 60)
        return f"{h}h {mm:02d}m" if h else f"{mm} min"
    text = (f"{NAMES[best.mode].capitalize()}, as you asked, is about {hrs(best.minutes)} door to door" if chosen else
            f"{NAMES[best.mode].capitalize()} is best door to door at about {hrs(best.minutes)}")
    if best.from_hub:
        text += f", leaving from {best.from_hub}"
    text += "."
    if others:
        o = others[0]
        diff = o.minutes - best.minutes
        cheaper = o.fare_high < best.fare_low
        if diff >= 0:
            text += (f" {NAMES[o.mode].capitalize()} takes {hrs(diff)} longer" + (" but costs less." if cheaper else "."))
        else:
            text += f" {NAMES[o.mode].capitalize()} is {hrs(-diff)} faster" + (" and costs less." if cheaper else ".")
    if skipped:
        text += " Left out: " + "; ".join(skipped[:2]) + "."
    return text


_PRICE = re.compile(r"(?:₹|rs\.?|inr|\$|usd|€|eur|£|gbp)\s?([\d,]{2,7})", re.I)


def fares_from_text(text: str, currency: str) -> tuple[float, float] | None:
    """A fare range from search results ("flights from ₹4,312"), ignoring numbers that cannot be a fare."""
    lo_cap, hi_cap = (800, 400000) if currency == "INR" else (25, 8000)
    found = sorted({int(n.replace(",", "")) for n in _PRICE.findall(text or "")
                    if lo_cap <= int(n.replace(",", "") or 0) <= hi_cap})
    if len(found) < 2:
        return None
    mid = found[len(found) // 2]
    return float(found[0]), float(max(mid, found[0]))


# ---------- where to stay ----------

def _stay_query(lat: float, lon: float, radius: int) -> str:
    return (f"[out:json][timeout:8];(nwr[tourism~\"^(hotel|hostel|guest_house|apartment)$\"][name]"
            f"(around:{radius},{lat},{lon}););out center tags 40;")


def tier(budget_per_day: float, currency: str) -> str:
    """Which kind of stay the daily budget points to."""
    night = STAY_NIGHT["INR" if currency == "INR" else "USD"]
    rate = 1.0 if currency == "INR" else RATE.get(currency, 1.0)
    if budget_per_day < night["guest_house"] * rate * 1.5:
        return "hostel"
    if budget_per_day < night["hotel"] * rate * 1.6:
        return "guest_house"
    return "hotel"


def night_price(kind: str, currency: str, stars: int = 0, city: str = "") -> float:
    night = STAY_NIGHT["INR" if currency == "INR" else "USD"]
    rate = 1.0 if currency == "INR" else RATE.get(currency, 1.0)
    index = STAY_INDEX.get(city, 1.0) if currency == "INR" else 1.0
    price = night.get(kind, night["hotel"]) * (1 + 0.35 * max(0, stars - 3)) * rate * index
    return round(price, -1 if currency == "INR" else 0)


def pick_stay(elements: list[dict], centre: tuple[float, float], want: str, currency: str, nights: int,
              people: int, city: str = "") -> StayInfo | None:
    """The stay closest to the day's stops among the kind the budget points to (any kind when none is near)."""
    rows = []
    for el in elements:
        tags = el.get("tags") or {}
        lat = el.get("lat") or (el.get("center") or {}).get("lat")
        lon = el.get("lon") or (el.get("center") or {}).get("lon")
        if not tags.get("name") or lat is None or lon is None:
            continue
        kind = tags.get("tourism", "")
        if kind not in ("hotel", "hostel", "guest_house", "apartment", "motel", "chalet"):
            continue   # only places that are stays
        try:
            stars = int(str(tags.get("stars", "0"))[:1])
        except ValueError:
            stars = 0
        km = haversine_km(centre, (float(lat), float(lon)))
        fit = 0 if kind == want else 1
        rows.append((fit, km, kind, stars, tags, float(lat), float(lon)))
    if not rows:
        return None
    fit, km, kind, stars, tags, lat, lon = sorted(rows, key=lambda r: (r[0], r[1]))[0]
    rooms = math.ceil(max(1, people) / 2)
    per_night = night_price(kind, currency, stars, city) * rooms
    area = english_area(tags, "addr:suburb", "addr:street")
    return StayInfo(name=display_name(tags, kind, area), kind=kind.replace("_", " "), area=area[:60], lat=lat, lon=lon,
                    km_to_stops=round(km, 1), per_night=per_night, nights=nights, total=per_night * nights,
                    url=(tags.get("website") or "")[:300] if str(tags.get("website", "")).startswith("https://") else "",
                    source="OpenStreetMap", note="Typical price for this kind of stay; check live rates before you book.")


async def find_stay(centre: tuple[float, float], want: str, currency: str, nights: int, people: int,
                    http: httpx.AsyncClient, timeout: float = 6, city: str = "") -> StayInfo | None:
    from app.tools.places import _fetch_overpass
    for radius in (1500, 4000):
        try:
            elements = await _fetch_overpass(_stay_query(centre[0], centre[1], radius), http, timeout)
        except Exception:
            elements = []
        stay = pick_stay(elements, centre, want, currency, nights, people, city)
        if stay:
            return stay
    return None


DAILY_ESSENTIALS = {"INR": 700, "USD": 30}   # per person per day: local transport, breakfast, water, a SIM's share


def essentials(currency: str, city: str, days: int, people: int) -> float:
    """What each day costs beyond the plan's stops on a trip away, for the whole group."""
    base = DAILY_ESSENTIALS["INR" if currency == "INR" else "USD"]
    rate = 1.0 if currency == "INR" else RATE.get(currency, 1.0)
    index = STAY_INDEX.get(city, 1.0) if currency == "INR" else 1.0
    return round(base * rate * index * max(1, days) * max(1, people), -1 if currency == "INR" else 0)


def stay_estimate(centre: tuple[float, float], want: str, currency: str, nights: int, people: int,
                  city: str = "") -> StayInfo:
    """When no stay could be read off the map, the nights are still priced, so the trip's total is honest."""
    rooms = math.ceil(max(1, people) / 2)
    per_night = night_price(want, currency, 0, city) * rooms
    kind = want.replace("_", " ")
    return StayInfo(name=f"A {kind} near your stops", kind=kind, lat=centre[0], lon=centre[1], km_to_stops=0,
                    per_night=per_night, nights=nights, total=per_night * nights, source="estimate",
                    note=f"Typical price for a {kind} here; I couldn't read hotels off the map just now.")


def headers() -> dict:
    return {"User-Agent": USER_AGENT}
