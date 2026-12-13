"""Moods: Saunter's internal list of what kind of day someone is after (app/data/moods.json).

A mood is not a place type. "Slow and quiet" means fewer stops, low crowds and gardens or cafes; "Sunrise and
views" means an early start timed to first light. The router may pick up to 3 by id, the page offers them as
chips, and each one turns into interests, an energy level and the getaway kinds that suit it. New moods are a
data change, not a code change.
"""

import json
from functools import lru_cache
from pathlib import Path

from app.contracts import Preferences

DATA = Path(__file__).resolve().parent.parent / "data" / "moods.json"


@lru_cache(maxsize=1)
def table() -> list[dict]:
    from app.contracts import MoodRow, valid_rows
    try:
        raw = json.loads(DATA.read_text(encoding="utf-8")).get("moods", [])
    except (OSError, ValueError, AttributeError):
        return []
    return valid_rows(MoodRow, raw, "moods")


def by_id() -> dict[str, dict]:
    return {m["id"]: m for m in table()}


def known(ids: list[str]) -> list[str]:
    """Only moods we have, each once, at most 3, in the order given."""
    index, out = by_id(), []
    for raw in ids:
        key = str(raw).strip().lower().replace(" ", "_").replace("-", "_")
        if key in index and key not in out:
            out.append(key)
    return out[:3]


def from_answer(text: str) -> list[str]:
    """A tapped answer to "what kind of day?" names a mood by its label."""
    low = text.strip().lower()
    return [m["id"] for m in table() if low and (m["label"].lower() == low or m["id"] == low)]


def for_prompt() -> str:
    return "; ".join(f'"{m["id"]}" ({m["label"].lower()})' for m in table())


def public() -> list[dict]:
    return [{"id": m["id"], "label": m["label"], "description": m["description"]} for m in table()]


def getaway_kinds(ids: list[str]) -> set[str]:
    index = by_id()
    return {k for i in ids if i in index for k in index[i].get("getaway_kinds", [])}


def wants(ids: list[str], best_time: str) -> bool:
    index = by_id()
    return any(index[i].get("best_time") == best_time for i in ids if i in index)


def apply(prefs: Preferences, ids: list[str]) -> None:
    """Fold the chosen moods into the preferences, never overriding what the person said outright."""
    index = by_id()
    for key in ids:
        mood = index.get(key)
        if not mood:
            continue
        for interest in mood.get("interests", []):
            if interest not in prefs.interests and len(prefs.interests) < 8:
                prefs.interests.append(interest)
        if mood.get("energy") and prefs.energy == "medium":
            prefs.energy = mood["energy"]
        prefs.avoid_crowds = prefs.avoid_crowds or bool(mood.get("quiet"))
        prefs.indoor_only = prefs.indoor_only or bool(mood.get("indoor"))
        prefs.kids = prefs.kids or bool(mood.get("kids"))
        if mood.get("occasion") and not prefs.occasion:
            prefs.occasion = mood["occasion"]
    if ids and not prefs.mood:
        prefs.mood = ", ".join(index[i]["label"].lower() for i in ids if i in index)[:160]
