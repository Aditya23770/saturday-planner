"""Place names a reader of English can read.

OpenStreetMap keeps a place's own name in its local script (Thai, Japanese, Tamil...) and, often, an English
one beside it. The plan keeps the local name, since that is what the sign says, and adds the English name in
brackets. A name already in Latin letters is shown as it is.
"""

from __future__ import annotations

import re
import unicodedata

# The name spelled out in English letters (Lal Qila), not translated (Red Fort): OpenStreetMap keeps these
# spellings as name:<language>-Latn or name:<language>_rm. An English name is the fallback.
_LATN = re.compile(r"^name:[a-z]{2,3}(-Latn(-[A-Za-z0-9]+)?|_rm)$")
EN_KEYS = ("name:en", "int_name", "official_name:en", "short_name:en", "alt_name:en", "name:latin")

# a plain English word for a kind of place, used when no English name exists at all
KIND_WORDS = {
    "worship": "place of worship", "heritage": "landmark", "pub": "bar", "live_music_bar": "music bar",
    "restaurant": "restaurant", "veg_restaurant": "vegetarian restaurant", "cafe": "cafe", "fast_food": "food stall",
    "food_court": "food court", "ice_cream": "dessert shop", "bakery": "bakery", "museum": "museum",
    "gallery": "gallery", "park": "park", "garden": "garden", "viewpoint": "viewpoint", "market": "market",
    "mall": "mall", "beach": "beach", "peak": "peak", "lake": "lake", "spa": "spa", "cinema": "cinema",
    "theatre": "theatre", "music_venue": "music venue", "arts_centre": "arts centre", "library": "library",
    "bookshop": "bookshop", "zoo": "zoo", "water_park": "water park", "adventure": "adventure spot",
    "arcade": "arcade", "playground": "playground", "board_games": "games shop",
    "hotel": "hotel", "hostel": "hostel", "guest_house": "guest house", "apartment": "serviced apartment",
    "motel": "motel", "chalet": "chalet",
}


def is_latin(text: str) -> bool:
    """True when every letter is a Latin letter (accents allowed), so an English reader can read it."""
    letters = [c for c in text if c.isalpha()]
    return all(unicodedata.name(c, "").startswith("LATIN") for c in letters)


def english_name(tags: dict) -> str:
    """The place's name in English letters: its spelled-out form first, then its English name, or ''."""
    keys = sorted(k for k in tags if _LATN.match(k)) + list(EN_KEYS)
    for key in keys:
        value = str(tags.get(key) or "").strip()
        if value and is_latin(value):
            return value
    return ""


def display_name(tags: dict, category: str = "", area: str = "", limit: int = 80) -> str:
    """The local name, with the English name in brackets when the local one isn't in Latin letters.
    With no English name anywhere, say in English what kind of place it is, and where.
    Over the limit, the local name is shortened so the English part always fits."""
    name = _display(tags, category, area)
    if len(name) <= limit:
        return name
    if name.endswith(")") and " (" in name:
        local, bracket = name.split(" (", 1)
        room = limit - len(bracket) - 3
        if room >= 8:
            return f"{local[:room].rstrip()}… ({bracket}"
    return name[:limit]


def _display(tags: dict, category: str, area: str) -> str:
    local = str(tags.get("name") or "").strip()
    english = english_name(tags)
    if not local:
        return english
    if is_latin(local):
        return local
    if english and english.lower() != local.lower():
        return f"{local} ({english})"
    kind = KIND_WORDS.get(category, "")
    if kind:
        where = f" in {area}" if area and is_latin(area) else ""
        return f"{local} (a {kind}{where})"
    return local


def english_area(tags: dict, *keys: str) -> str:
    """The first area tag with English letters: its own English form first, then the tag itself.
    A local-script area with no English form is left out rather than shown unreadable."""
    for key in keys:
        for value in (tags.get(f"{key}:en"), tags.get(key)):
            value = str(value or "").strip()
            if value and is_latin(value):
                return value
    return ""
