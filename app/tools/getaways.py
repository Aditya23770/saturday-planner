"""Getaways: places 1 to 7 hours' drive from a city, for a day trip or a weekend away.

The list is hand-picked (app/data/getaways.json) because "where could we go for the day from Bangalore" is a
question of taste and road time, not something a map query answers well. Each place carries a few named spots so
a trip can still be planned when live map data for a small town is thin. Costs are typical and labelled as such.
"""

import json
import math
from functools import lru_cache
from pathlib import Path

from app.contracts import Candidate, Preferences, TripInfo

DATA = Path(__file__).resolve().parent.parent / "data" / "getaways.json"
# a round trip by cab or own car, per km of one-way distance, and rooms for two people
PER_KM = {"INR": 26.0}
DAY_TRIP_MAX_H = 3.5      # one way; more than this leaves too little time there
WEEKEND_MAX_H = 7.5


@lru_cache(maxsize=1)
def _load() -> dict[str, list[dict]]:
    from pydantic import ValidationError

    from app.contracts import GetawayIn
    try:
        raw = json.loads(DATA.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    out: dict[str, list[dict]] = {}
    for city, rows in raw.items():
        for row in rows:
            try:
                out.setdefault(city, []).append(GetawayIn.model_validate(row).model_dump())
            except ValidationError:
                continue
    return out


def has_getaways(city: str) -> bool:
    return bool(_load().get(city))


def costs(dest: dict, prefs: Preferences, nights: int) -> tuple[float, float]:
    """Typical travel (one car per four people, there and back) and stay (one room per two, per night)."""
    cars = math.ceil(max(1, prefs.people) / 4)
    rooms = math.ceil(max(1, prefs.people) / 2)
    travel = round(dest["km"] * PER_KM.get(prefs.currency, 26.0) * cars, -1)
    stay = float(dest.get("stay", 3000) * rooms * nights)
    return travel, stay


def fitting(city: str, prefs: Preferences) -> list[dict]:
    """Destinations that fit the trip type, the time and the budget, best match first."""
    nights = 1 if prefs.trip == "weekend" else 0
    limit = WEEKEND_MAX_H if prefs.trip == "weekend" else DAY_TRIP_MAX_H
    rows = []
    for d in _load().get(city, []):
        if d["drive_h"] > limit:
            continue
        on_site = prefs.hours - (0 if nights else 2 * d["drive_h"])
        if not nights and on_site < 2.5:
            continue
        travel, stay = costs(d, prefs, nights)
        spend_left = prefs.budget - travel - stay
        if spend_left < 0:
            continue
        overlap = len(set(d.get("best_for", [])) & set(prefs.interests))
        if prefs.moods:   # the kind of day asked for: hills for nature, a beach for the sea, sunrise points
            from app.tools import moods
            overlap += 1.5 * (d["kind"] in moods.getaway_kinds(prefs.moods))
            if moods.wants(prefs.moods, "sunrise") and any(s.get("best_time") == "sunrise" for s in d["spots"]):
                overlap += 1.5
        if prefs.kids and d["kind"] == "wildlife":
            overlap += 1
        score = overlap * 2 - d["drive_h"] * (0.8 if nights else 1.2) + min(spend_left / max(prefs.budget, 1), 1)
        rows.append({**d, "travel": travel, "stay_cost": stay, "nights": nights, "score": round(score, 2)})
    return sorted(rows, key=lambda r: -r["score"])


def candidates(dest: dict, currency: str) -> list[Candidate]:
    out = []
    for i, s in enumerate(dest.get("spots", [])):
        out.append(Candidate(
            id=f"trip:{dest['id']}:{i}", name=s["name"], kind=s["kind"], category=s["category"],
            lat=dest["lat"] + 0.006 * (i % 3), lon=dest["lon"] + 0.006 * (i // 3), area=dest["name"],
            cost_pp=s["cost"], duration_min=s["minutes"], indoor=s.get("indoor", False),
            veg_friendly=True if s["category"] == "veg_restaurant" else None, source="hand-picked",
            note="Typical price; check before you go.", speciality=s.get("speciality", ""),
            best_time=s.get("best_time", ""), opens=s.get("opens", "")))
    return out


def sunrise_spot(cands: list[Candidate]) -> Candidate | None:
    return next((c for c in cands if c.best_time == "sunrise"), None)


def trip_info(dest: dict, start: str, hours: float) -> TripInfo:
    h, m = map(int, start.split(":"))
    drive = int(dest["drive_h"] * 60)
    arrive = h * 60 + m + drive
    end = h * 60 + m + int(hours * 60)
    note = ("Leave early to beat city traffic; the drive time assumes a clear road."
            if not dest.get("nights") else "Prices for the stay are typical for a mid-range room; book ahead.")
    return TripInfo(destination=dest["name"], km=dest["km"], drive_min=drive, travel_cost=dest["travel"],
                    stay_cost=dest["stay_cost"], nights=dest.get("nights", 0), leave_at=start,
                    back_by=f"{min(end, 23 * 60 + 59) // 60:02d}:{min(end, 23 * 60 + 59) % 60:02d}" if not dest.get("nights") else "",
                    note=note) if arrive else TripInfo()
