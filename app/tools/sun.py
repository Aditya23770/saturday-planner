"""Sunrise and sunset, worked out locally (NOAA's simple formula), so a sunrise spot can be timed with no call.

Accurate to a couple of minutes away from the poles, which is plenty for "be at the viewpoint by 6:05".
"""

import math
from datetime import date


def _event(lat: float, lon: float, day: date, utc_offset: float, rising: bool) -> int | None:
    """Minutes after local midnight, or None when the sun doesn't rise or set that day."""
    n = day.timetuple().tm_yday
    gamma = 2 * math.pi / 365 * (n - 1)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(gamma) - 0.032077 * math.sin(gamma)
                       - 0.014615 * math.cos(2 * gamma) - 0.040849 * math.sin(2 * gamma))
    decl = (0.006918 - 0.399912 * math.cos(gamma) + 0.070257 * math.sin(gamma) - 0.006758 * math.cos(2 * gamma)
            + 0.000907 * math.sin(2 * gamma) - 0.002697 * math.cos(3 * gamma) + 0.00148 * math.sin(3 * gamma))
    phi = math.radians(lat)
    cos_ha = (math.cos(math.radians(90.833)) / (math.cos(phi) * math.cos(decl))) - math.tan(phi) * math.tan(decl)
    if cos_ha < -1 or cos_ha > 1:
        return None
    ha = math.degrees(math.acos(cos_ha))
    utc_min = 720 - 4 * (lon + (ha if rising else -ha)) - eqtime
    return int(round(utc_min + utc_offset * 60)) % (24 * 60)


def times(lat: float, lon: float, day: date, utc_offset: float | None = None) -> dict:
    """{"sunrise": "06:32", "sunset": "17:58"} in local time. Without a known offset, the longitude guesses it."""
    offset = utc_offset if utc_offset is not None else round(lon / 15 * 2) / 2
    out = {}
    for key, rising in (("sunrise", True), ("sunset", False)):
        m = _event(lat, lon, day, offset, rising)
        out[key] = f"{m // 60:02d}:{m % 60:02d}" if m is not None else ""
    return out
