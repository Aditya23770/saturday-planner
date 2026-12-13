"""Tool: Saturday's forecast from Open-Meteo (free, no key), reduced to what changes the plan."""

from datetime import date, datetime, timedelta, timezone

import httpx

# WMO weather codes that mean rain, drizzle, showers or storms.
RAIN_CODES = set(range(51, 68)) | set(range(80, 83)) | {95, 96, 99}


def plan_date(utc_offset_hours: float, now: datetime | None = None) -> date:
    """Today if it is Saturday (local) and not late, else the coming Saturday."""
    now = (now or datetime.now(timezone.utc)) + timedelta(hours=utc_offset_hours)
    days = (5 - now.weekday()) % 7
    if days == 0 and now.hour >= 21:
        days = 7
    return (now + timedelta(days=days)).date()


def _hour(t: str) -> int:
    return int(t[11:13])


async def saturday_forecast(lat: float, lon: float, day: date, http: httpx.AsyncClient) -> dict:
    response = await http.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}", "timezone": "auto",
            "hourly": "temperature_2m,precipitation_probability,weather_code",
            "start_date": day.isoformat(), "end_date": day.isoformat(),
        },
        timeout=6,
    )
    response.raise_for_status()
    hourly = _hourly(response)
    hours = []
    for t, temp, prob, code in zip(hourly["time"], hourly["temperature_2m"],
                                   hourly["precipitation_probability"], hourly["weather_code"]):
        hours.append({"hour": _hour(t), "temp": temp, "rain_prob": prob or 0, "code": code})
    return {"date": day.isoformat(), "hours": hours}


def _hourly(response: httpx.Response) -> dict:
    """Open-Meteo's hourly series, held to OpenMeteoOut: equal-length series, sane rain chances."""
    from app.contracts import OpenMeteoOut
    return OpenMeteoOut.model_validate(response.json()).hourly.model_dump()


async def range_forecast(lat: float, lon: float, first: date, last: date, http: httpx.AsyncClient) -> dict[str, dict]:
    """One call for a span of days, split into the same per-day shape saturday_forecast returns."""
    response = await http.get(
        "https://api.open-meteo.com/v1/forecast",
        params={
            "latitude": f"{lat:.4f}", "longitude": f"{lon:.4f}", "timezone": "auto",
            "hourly": "temperature_2m,precipitation_probability,weather_code",
            "start_date": first.isoformat(), "end_date": last.isoformat(),
        },
        timeout=6,
    )
    response.raise_for_status()
    hourly = _hourly(response)
    days: dict[str, dict] = {}
    for t, temp, prob, code in zip(hourly["time"], hourly["temperature_2m"],
                                   hourly["precipitation_probability"], hourly["weather_code"]):
        days.setdefault(t[:10], {"date": t[:10], "hours": []})["hours"].append(
            {"hour": _hour(t), "temp": temp, "rain_prob": prob or 0, "code": code})
    return days


def score_day(summary: dict, events_that_day: int = 0) -> tuple[int, str]:
    """How good a day looks for being out, and the one reason that matters most."""
    score, reasons = 100, []
    risk = summary.get("rain_risk", "unknown")
    if risk == "high":
        score -= 40
        reasons.append(f"rain likely ({summary.get('max_rain_prob', 0)}%)")
    elif risk == "some":
        score -= 15
        reasons.append(f"some chance of rain ({summary.get('max_rain_prob', 0)}%)")
    elif risk == "low":
        reasons.append("dry")
    temps = summary.get("temps") or []
    if temps and max(temps) > 35:
        score -= 10
        reasons.append(f"hot, up to {max(temps):.0f}°C")
    elif temps and min(temps) < 8:
        score -= 10
        reasons.append(f"cold, down to {min(temps):.0f}°C")
    if events_that_day:
        score += min(15, 5 * events_that_day)
        reasons.append(f"{events_that_day} event{'s' if events_that_day > 1 else ''} found")
    if risk == "unknown":
        reasons.append("no forecast yet")
    text = ", ".join(reasons) or "looks fine"
    return score, text[0].upper() + text[1:]


def summarise(forecast: dict | None, start_hour: int, hours: float) -> dict:
    """Rain risk and temperature inside the planned window, checked against WeatherOut before it is used."""
    from app.contracts import WeatherOut
    return WeatherOut.model_validate(_summarise(forecast, start_hour, hours)).model_dump()


def _summarise(forecast: dict | None, start_hour: int, hours: float) -> dict:
    """Rain risk and temperature inside the planned window, plus which hours to keep indoors."""
    if not forecast or not forecast.get("hours"):
        return {"known": False, "text": "No forecast for that date yet, so the plan assumes fair weather and keeps an indoor backup.",
                "rainy_hours": [], "rain_risk": "unknown"}
    end_hour = min(23, start_hour + int(round(hours + 0.49)))
    window = [h for h in forecast["hours"] if start_hour <= h["hour"] <= end_hour] or forecast["hours"]
    rainy = [h["hour"] for h in window if h["rain_prob"] >= 50 or h["code"] in RAIN_CODES]
    temps = [h["temp"] for h in window if h["temp"] is not None]
    top = max((h["rain_prob"] for h in window), default=0)
    risk = "high" if len(rainy) >= 2 or top >= 70 else "some" if rainy or top >= 35 else "low"
    t = f"{min(temps):.0f}–{max(temps):.0f}°C" if temps else ""
    text = {
        "high": f"Rain likely ({top}% chance) during your window, {t}. Outdoor parts are kept short or swapped.",
        "some": f"Some chance of rain (up to {top}%), {t}. Outdoor time is early, with a dry backup.",
        "low": f"Dry ({top}% rain chance), {t}. Good for being outside.",
    }[risk]
    return {"known": True, "text": text, "rainy_hours": rainy, "rain_risk": risk, "max_rain_prob": top,
            "date": forecast.get("date"), "temps": temps}
