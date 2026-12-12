"""Typed shapes for everything that crosses a boundary: the request, the tools' output and the plan."""

from typing import Literal

from pydantic import BaseModel, Field, field_validator


class PlanRequest(BaseModel):
    """What the browser sends. Every field is optional: free text alone is enough."""

    text: str = Field("", max_length=800)
    city: str = Field("", max_length=60)
    budget: float | None = Field(None, ge=0, le=1_000_000)
    available_time: str = Field("", max_length=40)
    start_time: str = Field("", max_length=10)
    mood: str = Field("", max_length=160)
    interests: list[str] = Field(default_factory=list, max_length=10)
    constraints: list[str] = Field(default_factory=list, max_length=10)
    answers: dict[str, str] = Field(default_factory=dict)  # replies to clarifying questions

    @field_validator("interests", "constraints")
    @classmethod
    def _clean(cls, items: list[str]) -> list[str]:
        return [i.strip()[:40] for i in items if i and i.strip()]


Energy = Literal["low", "medium", "high"]


class Preferences(BaseModel):
    city: str = ""
    budget: float = 0           # total, in local currency
    currency: str = "INR"
    hours: float = 0            # time available
    start_time: str = "16:00"   # HH:MM
    energy: Energy = "medium"
    mood: str = ""
    interests: list[str] = Field(default_factory=list)
    vegetarian: bool = False
    vegan: bool = False
    avoid_crowds: bool = False
    indoor_only: bool = False
    other_constraints: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)   # defaults we filled in, shown to the user
    search_queries: list[str] = Field(default_factory=list)  # what the parser wants searched on the web


class Question(BaseModel):
    id: str
    text: str
    options: list[str] = Field(default_factory=list)


class Candidate(BaseModel):
    """A real place (or event) a tool found. The model may only plan with these ids."""

    id: str
    name: str
    kind: Literal["food", "activity", "event"]
    category: str
    lat: float | None = None
    lon: float | None = None
    area: str = ""
    cost_pp: float = 0
    duration_min: int = 60
    indoor: bool = True
    crowded: bool = False
    veg_friendly: bool | None = None
    tags: list[str] = Field(default_factory=list)
    source: str = "osm"
    url: str = ""
    note: str = ""


class Stop(BaseModel):
    candidate_id: str
    start: str               # HH:MM
    end: str                 # HH:MM
    title: str = ""
    kind: str = ""
    category: str = ""
    area: str = ""
    cost: float = 0
    travel_min: int = 0      # travel from the previous stop
    travel_cost: float = 0
    why: str = ""
    map_url: str = ""
    source: str = ""
    url: str = ""


class Issue(BaseModel):
    code: str
    severity: Literal["error", "warning"]
    message: str


class Plan(BaseModel):
    title: str = ""
    summary: str = ""
    stops: list[Stop] = Field(default_factory=list)
    total_cost: float = 0
    total_minutes: int = 0
    tradeoffs: list[str] = Field(default_factory=list)
    backup: str = ""          # plan B in a sentence or two
    weather_note: str = ""
    composed_by: Literal["model", "rules"] = "model"
    issues: list[Issue] = Field(default_factory=list)
