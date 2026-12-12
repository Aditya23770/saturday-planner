"""Check again: is a saved plan still good for its day? Fresh forecast and opening hours, no model call."""

from datetime import date

import httpx

from app.contracts import RecheckOut, RecheckRequest
from app.tools import geo, weather
from app.tools import hours as opening
from app.tools.planning import to_min


async def recheck(req: RecheckRequest, http: httpx.AsyncClient, today: date) -> dict:
    day = date.fromisoformat(req.date)
    if day < today:
        return RecheckOut(ok=False, weather="That day has passed.",
                          notes=["Plan it again for a new day to get fresh places and weather."]).model_dump()
    starts = [to_min(s.start) for s in req.stops]
    first, last = min(starts), max(to_min(s.end) for s in req.stops)
    notes: list[str] = []
    wx: dict = {"known": False, "text": "No forecast yet for that day.", "rainy_hours": []}
    if (day - today).days <= 15:
        try:
            point = await geo.geocode(req.city, http)
            if point:
                fc = await weather.saturday_forecast(point["lat"], point["lon"], day, http)
                wx = weather.summarise(fc, first // 60, max(1.0, (last - first) / 60))
        except Exception:   # the forecast is a bonus; opening hours still get checked
            pass
    wd = day.weekday()
    for s in req.stops:
        c, a, b = s.place, to_min(s.start), to_min(s.end)
        if c.hours and opening.day_text(c.hours, wd) == "closed that day":
            notes.append(f"{c.name} is closed that day.")
        elif c.hours and opening.open_at(c.hours, wd, a, b) is False:
            notes.append(f"{c.name} may be shut at {s.start}.")
        if not c.indoor and any(a // 60 <= h <= b // 60 for h in wx.get("rainy_hours", [])):
            notes.append(f"Rain is likely while you're at {c.name}; an indoor stop nearby would be safer.")
    return RecheckOut(ok=not notes, weather=wx.get("text") or "No forecast yet.", notes=notes).model_dump()
