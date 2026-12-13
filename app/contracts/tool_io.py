"""Contracts: a strict Pydantic schema for every model answer, every tool result and every streamed event.

Each model call names its contract. The prompt shows the model that contract as a JSON Schema, the answer is
validated against it, and a broken answer goes back to the model with the exact errors, at most twice
(LLMClient.chat_contract). Only then does the caller fall back to rules. Harmless shapes are normalised (a lone
string where a list belongs, "Plan" for "plan"); wrong types are errors, so they are retried, not guessed at.
"""

import json
import re
from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    ValidationError,
    model_validator,
)

# ---------- shared normalisers ----------

def _list(value: Any) -> Any:
    """null becomes [], one string becomes [string]; anything else that isn't a list is left to fail."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    return value


def _lower(value: Any) -> Any:
    return value.strip().lower() if isinstance(value, str) else value


def _trip_kind(value: Any) -> Any:
    """Keep the three trip kinds the app plans; any other label (week, trip, multi_day) means no hint."""
    return value if value in (None, "city", "day_trip", "weekend") else None


def _blank_none(value: Any) -> Any:
    return None if isinstance(value, str) and value.strip().lower() in ("", "null", "none", "unknown") else value


def _clamp_days(value: Any) -> Any:
    """A stay longer than we plan is still a stay: keep it in range rather than fail the whole reply."""
    return max(1, min(90, value)) if isinstance(value, int) and not isinstance(value, bool) else value


def _cap(n: int):
    return lambda v: v[:n] if isinstance(v, list) else v


_URL_IN_TEXT = re.compile(r"\(?(https?://[^\s)]+)\)?\s*$")


def _facts(n: int):
    """Models sometimes write a fact as one string, "text (url)". Turn that into the object form and drop
    any item that still has no page, so one stray line does not fail the whole summary."""
    def f(value: Any) -> Any:
        if not isinstance(value, list):
            return value
        out = []
        for item in value:
            if isinstance(item, str):
                m = _URL_IN_TEXT.search(item.strip())
                if not m:
                    continue
                item = {"text": item[:m.start()].strip(" -:;,") or item, "url": m.group(1)}
            if isinstance(item, dict) and isinstance(item.get("url"), str) and len(str(item.get("text") or "").strip()) >= 3:
                item = {**item, "text": str(item["text"])[:220]}
                out.append(item)
        return out[:n]
    return f


def _fares(n: int):
    """Keep only fare objects that carry a page and a number, so one odd entry does not fail the summary."""
    def f(value: Any) -> Any:
        if not isinstance(value, list):
            return value
        out = []
        for x in value:
            if not (isinstance(x, dict) and isinstance(x.get("url"), str) and isinstance(x.get("low"), (int, float))):
                continue
            mode = str(x.get("mode") or "").lower()
            for word, name in (("fl", "flight"), ("air", "flight"), ("train", "train"), ("rail", "train"),
                               ("bus", "bus"), ("coach", "bus"), ("ferry", "ferry"), ("boat", "ferry"),
                               ("car", "car"), ("cab", "car"), ("taxi", "car"), ("drive", "car")):
                if word in mode:
                    mode = name
                    break
            else:
                mode = "other"
            out.append({**x, "mode": mode})
        return out[:n]
    return f


def _trim(n: int):
    """Prose that runs long is cut at a word boundary: a too-long sentence is not worth a repair call."""
    def f(value: Any) -> Any:
        if isinstance(value, str) and len(value.strip()) > n:
            cut = value.strip()[:n]
            return (cut.rsplit(" ", 1)[0] if " " in cut[n // 2:] else cut).rstrip(" ,;:")
        return value
    return f


def Text(n: int, min_length: int = 0):
    return Annotated[str, BeforeValidator(_trim(n)), Field(min_length=min_length, max_length=n)]


StrList = Annotated[list[Text(200)], BeforeValidator(_list)]
HHMM = Annotated[Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")] | None, BeforeValidator(_blank_none)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)



# ---------- the interest vocabulary ----------
# Every interest the planner understands. The extractor must answer with these words; anything it says that
# means the same thing is mapped here, so "temples" and "mandir" both reach the place search as "spiritual".
INTERESTS = ("food", "music", "walks", "views", "beach", "spiritual", "art", "books", "movies", "games", "comedy",
             "history", "shopping", "theatre", "nightlife", "wellness", "adventure", "kids")
INTEREST_ALIASES = {
    "eat": "food", "eating": "food", "dinner": "food", "lunch": "food", "brunch": "food", "breakfast": "food",
    "cafe": "food", "cafes": "food", "coffee": "food", "tea": "food", "chai": "food", "seafood": "food",
    "street food": "food", "restaurant": "food", "restaurants": "food", "dessert": "food", "snacks": "food",
    "gig": "music", "gigs": "music", "concert": "music", "concerts": "music", "live music": "music", "jazz": "music",
    "walk": "walks", "walking": "walks", "park": "walks", "parks": "walks", "nature": "walks", "garden": "walks",
    "gardens": "walks", "lake": "walks", "trek": "adventure", "trekking": "adventure", "hike": "walks", "hiking": "walks",
    "adventurous": "adventure", "scuba": "adventure", "diving": "adventure", "snorkelling": "adventure",
    "snorkeling": "adventure", "rafting": "adventure", "paragliding": "adventure", "zipline": "adventure",
    "zip line": "adventure", "climbing": "adventure", "bungee": "adventure", "kayaking": "adventure",
    "surfing": "adventure", "water sports": "adventure", "skiing": "adventure", "safari": "adventure",
    "outdoors": "walks", "sunrise": "views", "sunset": "views", "viewpoint": "views", "viewpoints": "views",
    "view": "views", "scenic": "views", "hills": "views", "beaches": "beach", "sea": "beach", "coast": "beach",
    "seaside": "beach", "temple": "spiritual", "temples": "spiritual", "ghat": "spiritual", "ghats": "spiritual",
    "aarti": "spiritual", "mandir": "spiritual", "church": "spiritual", "mosque": "spiritual", "dargah": "spiritual",
    "gurudwara": "spiritual", "monastery": "spiritual", "religious": "spiritual", "pilgrimage": "spiritual",
    "meditation": "spiritual", "museum": "art", "museums": "art", "gallery": "art", "galleries": "art",
    "bookshop": "books", "bookstore": "books", "library": "books", "reading": "books", "movie": "movies",
    "film": "movies", "films": "movies", "cinema": "movies", "board games": "games", "arcade": "games",
    "bowling": "games", "gaming": "games", "stand-up": "comedy", "standup": "comedy", "improv": "comedy",
    "heritage": "history", "fort": "history", "forts": "history", "palace": "history", "monument": "history",
    "monuments": "history", "market": "shopping", "markets": "shopping", "mall": "shopping", "play": "theatre",
    "plays": "theatre", "drama": "theatre", "musical": "theatre", "theater": "theatre", "pub": "nightlife",
    "pubs": "nightlife", "bar": "nightlife", "bars": "nightlife", "club": "nightlife", "drinks": "nightlife",
    "brewery": "nightlife", "spa": "wellness", "massage": "wellness", "yoga": "wellness", "children": "kids",
    "family": "kids",
}


def canonical_interests(value: Any) -> Any:
    """Map each interest to the vocabulary and drop what isn't in it, so every one reaches a place search."""
    if not isinstance(value, list):
        return value
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            continue
        word = item.strip().lower()
        word = word if word in INTERESTS else INTEREST_ALIASES.get(word, INTEREST_ALIASES.get(word.rstrip("s"), ""))
        if word and word not in out:
            out.append(word)
    return out


# ---------- model answers ----------

class AskOut(Contract):
    id: Annotated[str, Field(min_length=1, max_length=30)]
    text: Text(160, 3)
    options: Annotated[StrList, Field(min_length=2, max_length=4), BeforeValidator(_cap(4))]


class RouterOut(Contract):
    """Model call 1: safety, scope and intent, plus every preference the message states."""
    safety: Annotated[Literal["ok", "injection", "prompt_extraction", "secrets", "unsafe"], BeforeValidator(_lower)] = "ok"
    scope: Annotated[Literal["in", "partial", "out"], BeforeValidator(_lower)] = "in"
    intent: Annotated[Literal["plan", "edit", "help", "chat"], BeforeValidator(_lower)] = "plan"
    reply: Text(600) = ""
    edit: Text(200) = ""
    kids: bool | None = None
    people: Annotated[int | None, Field(ge=1, le=60)] = None
    occasion: Annotated[Annotated[str, Field(max_length=60)] | None, BeforeValidator(_blank_none)] = None
    day: Annotated[Annotated[str, Field(max_length=60)] | None, BeforeValidator(_blank_none)] = None
    city: Annotated[Annotated[str, Field(max_length=80)] | None, BeforeValidator(_blank_none)] = None
    budget: Annotated[float | None, Field(ge=0, le=1_000_000)] = None
    currency: Annotated[Annotated[str, Field(pattern=r"^[A-Za-z]{3}$")] | None, BeforeValidator(_blank_none)] = None
    hours: Annotated[float | None, Field(ge=0, le=72)] = None
    start_time: HHMM = None
    energy: Annotated[Literal["low", "medium", "high"] | None, BeforeValidator(_lower), BeforeValidator(_blank_none)] = None
    interests: Annotated[StrList, BeforeValidator(canonical_interests), BeforeValidator(_list), BeforeValidator(_cap(8))] = []
    must_include: Annotated[list[Text(60)], BeforeValidator(_list), BeforeValidator(_cap(4))] = []
    sun_event: Annotated[Literal["sunrise", "sunset"] | None, BeforeValidator(_lower), BeforeValidator(_blank_none)] = None
    origin: Annotated[Text(60) | None, BeforeValidator(_blank_none)] = None   # the city they travel from
    day_end: Annotated[Annotated[str, Field(max_length=60)] | None, BeforeValidator(_blank_none)] = None
    vegetarian: bool | None = None
    vegan: bool | None = None
    avoid_crowds: bool | None = None
    indoor_only: bool | None = None
    step_free: bool | None = None
    other_constraints: Annotated[StrList, BeforeValidator(_cap(6))] = []
    search_queries: Annotated[StrList, BeforeValidator(_cap(2))] = []
    web_pages: Annotated[int | None, Field(ge=0, le=3)] = None
    trip: Annotated[Literal["city", "day_trip", "weekend"] | None, BeforeValidator(_trip_kind), BeforeValidator(_lower),
                    BeforeValidator(_blank_none)] = None
    days: Annotated[int | None, Field(ge=1, le=90), BeforeValidator(_clamp_days)] = None
    moods: Annotated[StrList, BeforeValidator(_cap(3))] = []
    ask: Annotated[list[AskOut], BeforeValidator(_list), BeforeValidator(_cap(3))] = []
    status: Text(120) = ""
    normalized: Text(400) = ""   # the latest message as one standalone request, resolved with the recent chat
    plan_type: Annotated[Literal["outing", "day_trip", "trip_away"] | None, BeforeValidator(_lower),
                         BeforeValidator(_blank_none)] = None
    country: Annotated[Text(60) | None, BeforeValidator(_blank_none)] = None
    # a neighbourhood or landmark inside "city" ("HSR Layout" in Bangalore); empty when the place is a city itself
    area: Annotated[Text(60) | None, BeforeValidator(_blank_none)] = None
    # how much planning the request needs, so a quick evening out is not given a week-long trip's time and effort
    complexity: Annotated[Literal["simple", "standard", "complex"] | None, BeforeValidator(_lower),
                          BeforeValidator(_blank_none)] = None
    travel_queries: Annotated[StrList, BeforeValidator(_cap(1))] = []
    # whether the earlier turns belong to this request: decided here, so later layers never guess
    context: Annotated[Literal["same_trip", "new_trip", "none"] | None, BeforeValidator(_lower),
                       BeforeValidator(_blank_none)] = None
    route: Annotated[StrList, BeforeValidator(_list), BeforeValidator(_cap(4))] = []   # the other cities, in order


class PickRow(Contract):
    id: Annotated[str, Field(min_length=1, max_length=40)]
    why: Text(300) = ""


class PickOut(Contract):
    """Trip turn: which destinations to compare."""
    status: Text(120) = ""
    picks: Annotated[list[PickRow], BeforeValidator(_list), BeforeValidator(_cap(3)), Field(min_length=1)]


class StopOut(Contract):
    id: Annotated[str, Field(min_length=1, max_length=80)]
    minutes: Annotated[int, Field(ge=10, le=300)]
    why: Text(500) = ""


class OptionOut(Contract):
    label: Text(60) = ""
    title: Text(120) = ""
    summary: Text(600) = ""
    stops: Annotated[list[StopOut], Field(min_length=1, max_length=6)]
    tradeoffs: Annotated[StrList, BeforeValidator(_cap(4))] = []
    backup: Text(400) = ""


class WriterOut(Contract):
    """The writer agent (generateFinalPlan): the words for a plan that is already chosen and checked."""
    summary: Text(600) = ""
    why: Annotated[dict[Annotated[str, Field(max_length=80)], Text(500)], Field(max_length=6)] = {}
    tradeoffs: Annotated[StrList, BeforeValidator(_cap(3))] = []
    backup: Text(400) = ""


class DroppedOut(Contract):
    """A good place the planner left out because one of the user's own limits ruled it out."""
    id: Annotated[str, Field(min_length=1, max_length=80)]
    blocked_by: Annotated[Literal["budget", "time", "weather", "hours"], BeforeValidator(_lower)]
    note: Text(160) = ""


def _drop_bad(value: Any) -> Any:
    # a dropped list is a nice-to-have: keep the rows that make sense, never fail the plan over it
    if not isinstance(value, list):
        return []
    keep = [v for v in value if isinstance(v, dict) and v.get("id")
            and str(v.get("blocked_by", "")).lower() in ("budget", "time", "weather", "hours")]
    return keep[:3]


class ExtraOut(Contract):
    """Something worth buying or trying in the place, found on a web page by findLocalSpecials: a famous dish, a
    thing the place is known to sell (gadgets, books, antiques, an auction, a local craft) or an experience."""
    title: Annotated[str, Field(min_length=1, max_length=90)]
    kind: Annotated[Literal["food", "shopping", "experience", "other"], BeforeValidator(_lower)] = "other"
    city: Text(60) = ""
    why: Text(220) = ""
    where: Text(120) = ""
    price_note: Text(80) = ""
    url: Text(300) = ""


def _extras(value: Any) -> Any:
    # ideas are a nice-to-have: keep the rows that parse, never fail the plan over them
    if not isinstance(value, list):
        return []
    good = []
    for row in value[:8]:
        try:
            good.append(ExtraOut.model_validate(row))
        except Exception:
            continue
    return good[:6]


CORRECTABLE = ("budget", "hours", "people", "kids", "vegetarian", "avoid_crowds", "step_free", "indoor_only")


class CorrectionOut(Contract):
    """The planner going back on something the first step misread, quoting the user's own words for it."""
    field: Literal["budget", "hours", "people", "kids", "vegetarian", "avoid_crowds", "step_free", "indoor_only"]
    value: float | bool
    said: Annotated[str, Field(min_length=1, max_length=120)]


def _corrections(value: Any) -> Any:
    # a correction is a nice-to-have: keep the rows that make sense, never fail the plan over it
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, dict) and v.get("field") in CORRECTABLE and str(v.get("said") or "").strip()
            and isinstance(v.get("value"), (int, float, bool))][:4]


class ComposeOut(Contract):
    """Model call 2: one to three plans (or one per day of a longer stay, up to 7), each a list of place ids
    with minutes and a reason, and for a trip the things worth buying or trying there."""
    options: Annotated[list[OptionOut], BeforeValidator(_cap(7)), Field(min_length=1)]
    dropped: Annotated[list[DroppedOut], BeforeValidator(_drop_bad)] = []
    extras: Annotated[list[ExtraOut], BeforeValidator(_extras)] = []
    corrections: Annotated[list[CorrectionOut], BeforeValidator(_corrections)] = []

    @model_validator(mode="before")
    @classmethod
    def _one_plan(cls, data: Any) -> Any:
        # one plan sent on its own is the same answer, so wrap it rather than spend a retry
        if isinstance(data, dict) and "options" not in data and "stops" in data:
            # the lists that belong to the whole answer stay at the top, not inside the one plan
            top = {k: data[k] for k in ("dropped", "extras", "corrections") if k in data}
            return {"options": [{k: v for k, v in data.items() if k not in top}], **top}
        return data


# ---------- tool results ----------

class WeatherOut(Contract):
    known: bool
    text: Annotated[str, Field(min_length=1)]
    rainy_hours: list[Annotated[int, Field(ge=0, le=23)]] = []
    rain_risk: Literal["low", "some", "high", "unknown"]
    max_rain_prob: Annotated[int | float, Field(ge=0, le=100)] = 0
    date: str | None = None
    temps: list[float] = []


class SpotIn(Contract):
    name: Annotated[str, Field(min_length=1)]
    category: str
    kind: Literal["food", "activity", "event"]
    minutes: Annotated[int, Field(ge=10, le=300)]
    cost: Annotated[float, Field(ge=0)]
    indoor: bool = False
    speciality: Annotated[str, Field(max_length=160)] = ""
    best_time: Literal["", "sunrise", "morning", "afternoon", "sunset", "evening", "night"] = ""
    opens: Annotated[str, Field(pattern=r"^$|^([01]\d|2[0-3]):[0-5]\d$")] = ""


class GetawayIn(Contract):
    id: Annotated[str, Field(pattern=r"^[a-z_]+$")]
    name: str
    lat: Annotated[float, Field(ge=-90, le=90)]
    lon: Annotated[float, Field(ge=-180, le=180)]
    km: Annotated[float, Field(gt=0, le=800)]
    drive_h: Annotated[float, Field(gt=0, le=12)]
    kind: str
    best_for: list[str]
    stay: Annotated[float, Field(ge=0)]
    speciality: Annotated[str, Field(max_length=200)] = ""
    spots: Annotated[list[SpotIn], Field(min_length=2)]


class LeadOut(Contract):
    name: Annotated[str, Field(min_length=1)]
    url: str = ""
    note: str = ""


# ---------- raw answers from outside services and data files ----------
# Each is checked where it enters. A whole answer that breaks its contract counts as that service failing,
# so the usual fallback runs; one bad row inside a good answer is dropped and the rest are kept (valid_rows).

def _num(value: Any) -> Any:
    """Nominatim sends coordinates as strings."""
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return value
    return value


Lat = Annotated[float, BeforeValidator(_num), Field(ge=-90, le=90)]
Lon = Annotated[float, BeforeValidator(_num), Field(ge=-180, le=180)]


class ChatChoice(Contract):
    message: dict


class ChatUsage(Contract):
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_tokens: int | None = None
    prompt_tokens_details: dict | None = None


class ChatResponse(Contract):
    """The OpenAI-compatible envelope around a model answer."""
    choices: Annotated[list[ChatChoice], Field(min_length=1)]
    usage: ChatUsage | None = None

    @model_validator(mode="after")
    def _content(self):
        content = self.choices[0].message.get("content")
        if content is not None and not isinstance(content, str):
            raise ValueError("choices[0].message.content must be text")
        return self


class OpenMeteoHourly(Contract):
    time: Annotated[list[Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")]], Field(min_length=1)]
    temperature_2m: list[float | None]
    precipitation_probability: list[Annotated[float, Field(ge=0, le=100)] | None]
    weather_code: list[int | None]

    @model_validator(mode="after")
    def _same_length(self):
        n = len(self.time)
        if any(len(x) != n for x in (self.temperature_2m, self.precipitation_probability, self.weather_code)):
            raise ValueError("hourly series have different lengths")
        return self


class OpenMeteoOut(Contract):
    hourly: OpenMeteoHourly


class OverpassElement(Contract):
    type: Literal["node", "way", "relation"]
    id: int
    lat: Lat | None = None
    lon: Lon | None = None
    center: dict | None = None
    tags: dict[str, str] = {}

    @model_validator(mode="after")
    def _located_and_named(self):
        c = self.center or {}
        if (self.lat is None or self.lon is None) and not (isinstance(c.get("lat"), (int, float))
                                                          and isinstance(c.get("lon"), (int, float))):
            raise ValueError("no position")
        if not self.tags.get("name", "").strip():
            raise ValueError("no name")
        return self


class NominatimRow(Contract):
    lat: Lat
    lon: Lon
    name: str = ""
    category: str = "amenity"
    type: str = ""
    osm_type: Literal["node", "way", "relation"] = "node"
    osm_id: int | None = None
    extratags: dict | None = None
    address: dict | None = None
    namedetails: dict | None = None


class GeocodeRow(Contract):
    lat: Lat
    lon: Lon


class SearchHit(Contract):
    """One web search result, whichever provider answered (Firecrawl, Tavily or the keyless fallback)."""
    title: Annotated[str, Field(max_length=300)] = ""
    url: Annotated[str, Field(pattern=r"^https?://\S+$", max_length=600)]
    snippet: Annotated[str, BeforeValidator(lambda v: (v or "")[:600] if isinstance(v, str) or v is None else v)] = ""


class CuratedRow(Contract):
    id: Annotated[str, Field(pattern=r"^cur-[a-z0-9-]+$")]
    name: Annotated[str, Field(min_length=1)]
    category: Annotated[str, Field(min_length=1)]
    lat: Lat | None = None
    lon: Lon | None = None
    area: str = ""
    cost: Annotated[float, Field(ge=0)] | None = None
    minutes: Annotated[int, Field(ge=10, le=300)] | None = None
    indoor: bool | None = None
    crowded: bool = False
    veg: bool | None = None
    note: str = ""
    tags: StrList = []
    speciality: Annotated[str, Field(max_length=160)] = ""
    best_time: Literal["", "sunrise", "morning", "afternoon", "sunset", "evening", "night"] = ""


class MoodRow(Contract):
    """One row of app/data/moods.json."""
    id: Annotated[str, Field(pattern=r"^[a-z_]{3,30}$")]
    label: Annotated[str, Field(min_length=2, max_length=30)]
    description: Annotated[str, Field(min_length=10, max_length=160)]
    interests: Annotated[list[Annotated[str, Field(max_length=20)]], Field(max_length=6)] = []
    energy: Literal["low", "medium", "high"] | None = None
    quiet: bool = False
    indoor: bool = False
    kids: bool = False
    occasion: Annotated[str, Field(max_length=30)] = ""
    best_time: Literal["", "sunrise", "morning", "afternoon", "sunset", "evening", "night"] = ""
    getaway_kinds: list[str] = []
    words: list[str] = []


class ExampleItem(Contract):
    label: Annotated[str, Field(min_length=1, max_length=40)]
    text: Annotated[str, Field(min_length=1, max_length=400)]


class PageConfig(Contract):
    """public/config.json: what the page and the help reply read."""
    examples: list[ExampleItem] = []
    loader: StrList = []


def valid_rows(contract, rows: Any, label: str = "") -> list[dict]:
    """Keep the rows that meet the contract, drop the rest, and log how many were dropped."""
    import logging
    if not isinstance(rows, list):
        raise ValueError(f"{label or contract.__name__}: expected a list, got {type(rows).__name__}")
    out, dropped = [], 0
    for row in rows:
        try:
            out.append(contract.model_validate(row).model_dump())
        except ValidationError:
            dropped += 1
    if dropped:
        logging.getLogger(__name__).info("%s: dropped %d of %d rows that broke the contract",
                                         label or contract.__name__, dropped, len(rows))
    return out


# ---------- streamed events (what the browser and the evaluation read) ----------

class StepEvent(Contract):
    type: Literal["step"]
    id: str
    label: str
    status: Literal["running", "done", "failed", "fallback", "skipped"]
    detail: str = ""
    tool: str = ""
    ms: int | None = None


class StatusEvent(Contract):
    type: Literal["status"]
    text: Annotated[str, Field(min_length=1, max_length=80)]


class ReplyEvent(Contract):
    type: Literal["reply"]
    kind: Literal["refused", "help", "chat", "out_of_scope"]
    text: Annotated[str, Field(min_length=1)]
    suggestions: list = []


class ClarifyEvent(Contract):
    type: Literal["clarify"]
    questions: Annotated[list[AskOut], Field(min_length=1, max_length=3)]


class PlanEvent(Contract):
    type: Literal["plan"]
    plan: dict
    options: Annotated[list[dict], Field(min_length=1, max_length=3)]
    budget: float
    currency: str
    hours: float

    @model_validator(mode="after")
    def _first_is_plan(self):
        if self.options[0] != self.plan:
            raise ValueError("options[0] must be the plan")
        return self


EVENTS: dict[str, type[Contract]] = {"step": StepEvent, "status": StatusEvent, "reply": ReplyEvent,
                                     "clarify": ClarifyEvent, "plan": PlanEvent}


def check_event(event: dict) -> None:
    """Raise if a streamed event breaks its contract. Types without one (prefs, weather, leads, days, done) pass."""
    contract = EVENTS.get(event.get("type", ""))
    if contract is not None:
        contract.model_validate(event)


# ---------- helpers for prompts and retries ----------

def schema_text(contract: type[BaseModel]) -> str:
    """The contract as compact JSON Schema, for the prompt. Static per contract, so the prefix cache keeps it."""
    schema = contract.model_json_schema()

    def strip(node: Any) -> Any:
        if isinstance(node, dict):
            return {k: strip(v) for k, v in node.items() if k not in ("title", "description")}
        if isinstance(node, list):
            return [strip(v) for v in node]
        return node
    return json.dumps(strip(schema), separators=(",", ":"))


def errors_text(exc: ValidationError, limit: int = 6) -> str:
    """The validation errors in a form the model can act on: where, and what was wrong."""
    rows = []
    for err in exc.errors()[:limit]:
        where = ".".join(str(p) for p in err["loc"]) or "(top level)"
        msg = re.sub(r"\s+", " ", err["msg"])
        rows.append(f"{where}: {msg}")
    return "; ".join(rows)


# ---------- requests for instant changes (round 6) ----------
# The browser sends back places the server itself produced, so these are strict: anything else is a 422.

from app.contracts.models import (
    Candidate,  # noqa: E402  (schemas import nothing from here)
)

Clock = Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]


class RescheduleStop(BaseModel):
    model_config = ConfigDict(extra="ignore")
    place: Candidate
    minutes: Annotated[int, Field(ge=10, le=300)]
    why: Text(300) = ""
    alternatives: Annotated[list[Candidate], Field(max_length=3)] = []


class RescheduleRequest(BaseModel):
    """Swap: the stops in order, as they should be after the change."""
    model_config = ConfigDict(extra="ignore")
    prefs: dict
    city: Annotated[str, Field(min_length=1, max_length=80)]
    stops: Annotated[list[RescheduleStop], Field(min_length=1, max_length=6)]


class RecheckStop(BaseModel):
    model_config = ConfigDict(extra="ignore")
    place: Candidate
    start: Clock
    end: Clock


class RecheckRequest(BaseModel):
    """Check again: a saved plan's city, day and stops."""
    model_config = ConfigDict(extra="ignore")
    city: Annotated[str, Field(min_length=1, max_length=80)]
    date: Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}$")]
    stops: Annotated[list[RecheckStop], Field(min_length=1, max_length=8)]


class RecheckOut(Contract):
    ok: bool
    weather: str
    notes: Annotated[list[Text(200)], Field(max_length=10)] = []


# ---------- web research (searchWeb's second step: the model reads the scraped pages) ----------

_CURRENCY_WORDS = {"₹": "INR", "rs": "INR", "rs.": "INR", "inr": "INR", "rupee": "INR", "rupees": "INR",
                   "$": "USD", "us$": "USD", "usd": "USD", "€": "EUR", "eur": "EUR", "£": "GBP", "gbp": "GBP",
                   "rm": "MYR", "myr": "MYR", "฿": "THB", "thb": "THB", "baht": "THB", "s$": "SGD", "sgd": "SGD",
                   "aed": "AED", "dhs": "AED", "¥": "JPY", "jpy": "JPY"}


def _currency(value: Any) -> Any:
    """Pages write rupees as ₹, Rs or Rs.; the checks compare ISO codes, so turn the common forms into one."""
    if not isinstance(value, str):
        return value
    v = value.strip()
    return _CURRENCY_WORDS.get(v.lower(), v.upper() if len(v) == 3 and v.isalpha() else v)


Currency = Annotated[str, BeforeValidator(_currency), Field(min_length=3, max_length=3)]


class ResearchFact(Contract):
    text: Text(220, min_length=3)
    url: Annotated[str, Field(pattern=r"^https?://\S+$", max_length=600)]


class WebPlace(Contract):
    """One place an itinerary page recommends, as the page names it."""
    name: Text(80, min_length=2)
    city: Text(60) = ""
    kind: Annotated[str, BeforeValidator(_lower), Field(max_length=20)] = "other"
    area: Text(60) = ""
    note: Text(200) = ""
    url: Annotated[str, Field(pattern=r"^https?://\S+$", max_length=600)]


def _web_places(n: int):
    def f(value: Any) -> Any:
        if not isinstance(value, list):
            return value
        return [x for x in value if isinstance(x, dict) and str(x.get("name") or "").strip()
                and str(x.get("url") or "").startswith("http")][:n]
    return f


class WebPlacesOut(Contract):
    """What the itinerary pages recommend, for the planner to plan from."""
    summary: Text(3000) = ""
    places: Annotated[list[WebPlace], BeforeValidator(_web_places(40))] = []


class ResearchFare(Contract):
    mode: Literal["flight", "train", "bus", "car", "ferry", "other"]
    low: Annotated[float, Field(ge=0)]
    high: Annotated[float, Field(ge=0)] = 0
    currency: Currency
    one_way: bool = True
    url: Annotated[str, Field(pattern=r"^https?://\S+$", max_length=600)]


class ResearchBand(Contract):
    low: Annotated[float, Field(ge=0)] = 0
    high: Annotated[float, Field(ge=0)] = 0
    currency: Annotated[str, BeforeValidator(_currency), Field(max_length=3)] = ""
    url: Annotated[str, Field(max_length=600)] = ""


def _prices(n: int):
    """Keep only price objects with a number, a currency and a page; turn "27" into 27."""
    def f(value: Any) -> Any:
        if not isinstance(value, list):
            return value
        out = []
        for x in value:
            if not isinstance(x, dict) or not isinstance(x.get("url"), str):
                continue
            amount = x.get("amount")
            if isinstance(amount, str):
                try:
                    amount = float(amount.replace(",", "").strip())
                except ValueError:
                    continue
            if not isinstance(amount, (int, float)) or amount <= 0 or not x.get("currency"):
                continue
            per = str(x.get("per") or "trip").lower().replace(" ", "_").replace("-", "_")
            if per not in ("night", "person", "day", "one_way", "return", "trip", "ticket", "meal"):
                per = "trip"
            out.append({**x, "amount": float(amount), "per": per})
        return out[:n]
    return f


class ResearchPrice(Contract):
    """One price as the page wrote it. The code fills amount_inr and rate_note from today's rate; the
    planner and the writer read both, so nothing is converted by the model."""
    label: Text(120, min_length=2)
    amount: Annotated[float, Field(gt=0)]
    currency: Currency
    per: Literal["night", "person", "day", "one_way", "return", "trip", "ticket", "meal"] = "trip"
    url: Annotated[str, Field(pattern=r"^https?://\S+$", max_length=600)]
    amount_inr: float = 0
    rate_note: Text(160) = ""


class ResearchOut(Contract):
    """What the pages say that the trip needs. summary stays under about 1,500 tokens."""
    summary: Text(5000) = ""
    facts: Annotated[list[ResearchFact], BeforeValidator(_facts(12))] = []
    fares: Annotated[list[ResearchFare], BeforeValidator(_fares(4))] = []
    prices: Annotated[list[ResearchPrice], BeforeValidator(_prices(12))] = []
    stay_per_night: ResearchBand | None = None
    daily_spend: ResearchBand | None = None
    sources: Annotated[list[str], Field(max_length=10)] = []
