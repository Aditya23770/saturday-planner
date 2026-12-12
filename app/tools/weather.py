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
    hourly = response.json()["hourly"]
    hours = []
    for t, temp, prob, code in zip(hourly["time"], hourly["temperature_2m"],
                                   hourly["precipitation_probability"], hourly["weather_code"]):
        hours.append({"hour": _hour(t), "temp": temp, "rain_prob": prob or 0, "code": code})
    return {"date": day.isoformat(), "hours": hours}


def summarise(forecast: dict | None, start_hour: int, hours: float) -> dict:
    """Rain risk and temperature inside the planned window, plus which hours to keep indoors."""
    if not forecast or not forecast.get("hours"):
        return {"known": False, "text": "Forecast unavailable, so the plan keeps an indoor backup.",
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
            "date": forecast.get("date")}
