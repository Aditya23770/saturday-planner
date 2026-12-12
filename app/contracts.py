"""Contracts: a strict Pydantic schema for every model answer, every tool result and every streamed event.

Each model call names its contract. The prompt shows the model that contract as a JSON Schema, the answer is
validated against it, and a broken answer goes back to the model with the exact errors, at most twice
(LLMClient.chat_contract). Only then does the caller fall back to rules. Harmless shapes are normalised (a lone
string where a list belongs, "Plan" for "plan"); wrong types are errors, so they are retried, not guessed at.
"""

import json
import re
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, ValidationError, model_validator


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


def _blank_none(value: Any) -> Any:
    return None if isinstance(value, str) and value.strip().lower() in ("", "null", "none", "unknown") else value


def _cap(n: int):
    return lambda v: v[:n] if isinstance(v, list) else v


StrList = Annotated[list[Annotated[str, Field(max_length=200)]], BeforeValidator(_list)]
HHMM = Annotated[Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")] | None, BeforeValidator(_blank_none)]


class Contract(BaseModel):
    model_config = ConfigDict(extra="ignore", str_strip_whitespace=True)


# ---------- model answers ----------

class AskOut(Contract):
    id: Annotated[str, Field(min_length=1, max_length=30)]
    text: Annotated[str, Field(min_length=3, max_length=160)]
    options: Annotated[StrList, Field(min_length=2, max_length=4), BeforeValidator(_cap(4))]


class RouterOut(Contract):
    """Model call 1: safety, scope and intent, plus every preference the message states."""
    safety: Annotated[Literal["ok", "injection", "unsafe"], BeforeValidator(_lower)] = "ok"
    scope: Annotated[Literal["in", "partial", "out"], BeforeValidator(_lower)] = "in"
    intent: Annotated[Literal["plan", "edit", "help", "chat"], BeforeValidator(_lower)] = "plan"
    reply: Annotated[str, Field(max_length=600)] = ""
    edit: Annotated[str, Field(max_length=200)] = ""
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
    interests: Annotated[StrList, BeforeValidator(_cap(8))] = []
    vegetarian: bool | None = None
    vegan: bool | None = None
    avoid_crowds: bool | None = None
    indoor_only: bool | None = None
    step_free: bool | None = None
    other_constraints: Annotated[StrList, BeforeValidator(_cap(6))] = []
    search_queries: Annotated[StrList, BeforeValidator(_cap(2))] = []
    web_pages: Annotated[int | None, Field(ge=0, le=3)] = None
    trip: Annotated[Literal["city", "day_trip", "weekend"] | None, BeforeValidator(_lower), BeforeValidator(_blank_none)] = None
    ask: Annotated[list[AskOut], BeforeValidator(_list), BeforeValidator(_cap(3))] = []
    status: Annotated[str, Field(max_length=120)] = ""


class PickRow(Contract):
    id: Annotated[str, Field(min_length=1, max_length=40)]
    why: Annotated[str, Field(max_length=300)] = ""


class PickOut(Contract):
    """Trip turn: which destinations to compare."""
    status: Annotated[str, Field(max_length=120)] = ""
    picks: Annotated[list[PickRow], BeforeValidator(_list), BeforeValidator(_cap(3)), Field(min_length=1)]


class StopOut(Contract):
    id: Annotated[str, Field(min_length=1, max_length=80)]
    minutes: Annotated[int, Field(ge=10, le=300)]
    why: Annotated[str, Field(max_length=500)] = ""


class OptionOut(Contract):
    label: Annotated[str, Field(max_length=60)] = ""
    title: Annotated[str, Field(max_length=120)] = ""
    summary: Annotated[str, Field(max_length=600)] = ""
    stops: Annotated[list[StopOut], Field(min_length=1, max_length=6)]
    tradeoffs: Annotated[StrList, BeforeValidator(_cap(4))] = []
    backup: Annotated[str, Field(max_length=400)] = ""


class ComposeOut(Contract):
    """Model call 2: one to three plans, each a list of place ids with minutes and a reason."""
    options: Annotated[list[OptionOut], BeforeValidator(_cap(3)), Field(min_length=1)]

    @model_validator(mode="before")
    @classmethod
    def _one_plan(cls, data: Any) -> Any:
        # one plan sent on its own is the same answer, so wrap it rather than spend a retry
        if isinstance(data, dict) and "options" not in data and "stops" in data:
            return {"options": [data]}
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
        rows.append(f"{where}: {re.sub(r'\\s+', ' ', err['msg'])}")
    return "; ".join(rows)
