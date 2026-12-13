"""Typed shapes for everything that crosses a boundary: the request, the tools' output and the plan."""

from typing import Annotated, Literal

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
    answers: dict[Annotated[str, Field(max_length=40)], Annotated[str, Field(max_length=200)]] = Field(
        default_factory=dict, max_length=6)  # replies to clarifying questions
    lat: float | None = Field(None, ge=-90, le=90)   # from the browser, only if the user allows location
    lon: float | None = Field(None, ge=-180, le=180)
    day: str = Field("", max_length=40)          # "tomorrow", "Sunday", "2026-12-20"; default is Saturday
    occasion: str = Field("", max_length=60)     # "date", "friends", "family", "solo reset", "visitor"
    history: list["Turn"] = Field(default_factory=list, max_length=6)  # the last few turns, newest last
    previous: "PreviousPlan | None" = None       # the plan on screen, for follow-up edits
    avoid: list[Annotated[str, Field(max_length=80)]] = Field(default_factory=list, max_length=30)  # "not for me" places
    moods: list[Annotated[str, Field(max_length=30)]] = Field(default_factory=list, max_length=4)  # mood chips tapped
    session_id: str = Field("", max_length=64, pattern=r"^[A-Za-z0-9_-]*$")  # one conversation's id, for its own memory

    def has_input(self) -> bool:
        """Anything typed or tapped is enough to start: words, a mood, what it's for, a location or a detail."""
        return bool(self.text.strip() or self.city.strip() or self.interests or self.constraints or self.mood.strip()
                    or self.moods or self.occasion.strip() or self.answers or self.lat is not None
                    or self.day.strip() or self.available_time.strip() or self.start_time.strip() or self.budget is not None)

    @field_validator("interests", "constraints")
    @classmethod
    def _clean(cls, items: list[str]) -> list[str]:
        return [i.strip()[:40] for i in items if i and i.strip()]


class Turn(BaseModel):
    role: Literal["user", "assistant"]
    text: str = Field("", max_length=600)


class PreviousPlan(BaseModel):
    """What the browser keeps from the last plan so a follow-up can change one thing."""

    prefs: dict = Field(default_factory=dict)
    stop_ids: list[str] = Field(default_factory=list, max_length=8)
    stop_names: list[str] = Field(default_factory=list, max_length=8)
    # every day of a stay of several days, each day's stop names, so a follow-up can keep the days it doesn't change
    days: list[list[str]] = Field(default_factory=list, max_length=15)


Energy = Literal["low", "medium", "high"]


class Preferences(BaseModel):
    city: str = ""
    request: str = ""           # the message rewritten as one standalone request (internal, never shown)
    plan_type: str = ""         # "outing" | "day_trip" | "trip_away"
    area: str = ""              # a neighbourhood inside the city, e.g. "HSR" in Bangalore
    complexity: str = ""        # "simple" | "standard" | "complex": sets the time and effort the planner gets
    country: str = ""           # set when they named a country, not a city ("Malaysia")
    budget: float = 0           # total, in local currency
    currency: str = "INR"
    hours: float = 0            # time available
    start_time: str = "16:00"   # HH:MM
    date: str = ""              # ISO date of the outing
    day_label: str = ""         # "Saturday 19 Dec"
    occasion: str = ""
    energy: Energy = "medium"
    mood: str = ""
    interests: list[str] = Field(default_factory=list)
    vegetarian: bool = False
    vegan: bool = False
    avoid_crowds: bool = False
    indoor_only: bool = False
    step_free: bool = False
    other_constraints: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)   # defaults we filled in, shown to the user
    travel_queries: list[str] = Field(default_factory=list)  # what getting there, the nights and the days cost
    route: list[str] = Field(default_factory=list)  # a trip across cities: the cities after the first, in order
    search_queries: list[str] = Field(default_factory=list)  # what the parser wants searched on the web
    range: list[str] = Field(default_factory=list)  # ISO days to compare before planning; empty for one day
    web_pages: int | None = None  # 0..3 pages of fresh web context the model asked for; None means the default
    people: int = 1              # how many are going; the budget is the total for all of them
    kids: bool = False           # children are coming
    trip: str = ""               # "", "city", "day_trip" or "weekend"
    days: int = 1                # 1 for a day out; up to 15 for a longer stay, planned day by day
    total_days: int = 0          # 16 to 30 days: the whole stay, planned week by week (days is then the first week)
    weeks: int = 0               # how many weeks that stay covers; 0 for a stay planned day by day
    moods: list[str] = Field(default_factory=list)   # ids from app/data/moods.json: "sunrise_views", "slow_reset"
    start_given: bool = False    # the person chose the start time, so it is never moved for a sunrise
    end_by: str = ""             # HH:MM they must be done by ("back by noon"), when they said one
    inferred: list[str] = Field(default_factory=list)  # interests only the model read in, not words they used
    must_include: list[str] = Field(default_factory=list)  # concrete things they asked for: "a movie", "evening aarti"
    sun_event: str = ""          # "sunrise" or "sunset" when they want to catch one
    origin: str = ""             # the home city they travel from, for a trip away ("from Delhi")
    travel_mode: str = ""       # flight, train, bus or car, when they chose how to get there
    budget_assumed: bool = False  # no budget given (or "not sure"), so we picked a typical one for the place
    abroad: bool = False         # the trip leaves their home country, so a local SIM is worth listing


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
    hours: str = ""          # OpenStreetMap opening_hours, as tagged
    step_free: bool | None = None   # from the map's wheelchair tag: yes or limited, no, or unknown
    speciality: str = ""     # what the place is known for: "Sunrise above the clouds"
    best_time: Literal["", "sunrise", "morning", "afternoon", "sunset", "evening", "night"] = ""
    opens: str = ""          # HH:MM the gates open, when it matters for an early start


class Stop(BaseModel):
    candidate_id: str
    start: str               # HH:MM
    end: str                 # HH:MM
    title: str = ""
    kind: str = ""
    category: str = ""
    area: str = ""
    cost: float = 0
    open_note: str = ""      # "Open until 22:00" when the map has its hours
    travel_min: int = 0      # travel from the previous stop
    travel_cost: float = 0
    why: str = ""
    map_url: str = ""
    source: str = ""
    url: str = ""
    speciality: str = ""     # what it's known for, shown with the stop
    timing_note: str = ""    # "Timed for sunrise at 6:36", or why the best time didn't fit
    place: "Candidate | None" = None      # the place's own data, so a swap can be re-timed without memory
    alternatives: list["Candidate"] = Field(default_factory=list, max_length=3)   # what Swap offers


class Issue(BaseModel):
    code: str
    severity: Literal["error", "warning"]
    message: str


class TripInfo(BaseModel):
    """Getting to a destination outside the city and back. Costs are typical, for the whole group."""

    destination: str
    km: int = 0
    drive_min: int = 0          # one way
    travel_cost: float = 0      # there and back
    stay_cost: float = 0        # all nights
    nights: int = 0
    leave_at: str = ""          # HH:MM to set off from home
    back_by: str = ""           # HH:MM home again
    note: str = ""


class TravelOption(BaseModel):
    """One way to get there, door to door. Fares are per person, one way, typical (not live)."""

    mode: Literal["flight", "train", "bus", "car"]
    minutes: int = 0             # door to door
    main_minutes: int = 0        # hub to hub
    to_hub_minutes: int = 0      # home to the airport, station or bus stand
    from_hub_minutes: int = 0    # the far hub to the destination
    from_hub: str = ""
    to_hub: str = ""
    fare_low: float = 0
    fare_high: float = 0


class JourneyInfo(TravelOption):
    """Getting from the home city to a trip's destination: the best way and the next best."""

    mode: Literal["flight", "train", "bus", "car"] = "car"
    origin: str = ""
    destination: str = ""
    km: int = 0
    round_trip_total: float = 0  # there and back, for the whole group
    source: Literal["estimate", "web search"] = "estimate"
    international: bool = False
    others: list[TravelOption] = Field(default_factory=list)
    why: str = ""
    note: str = ""


class StayInfo(BaseModel):
    """Where to sleep on a trip away: near the middle of the plan's stops. Prices are typical."""

    name: str
    kind: str = "hotel"
    area: str = ""
    lat: float | None = None
    lon: float | None = None
    km_to_stops: float = 0
    per_night: float = 0         # all rooms for the group
    nights: int = 0
    total: float = 0
    url: str = ""
    source: str = "OpenStreetMap"
    note: str = ""


class WeekPlan(BaseModel):
    """One week of a stay planned week by week (16 to 30 days)."""
    week: int = 1
    dates: str = ""           # "Sat 2 Jan to Fri 8 Jan"
    days: int = 7             # the last week may be short
    title: str = ""
    base: str = ""            # where to stay that week
    highlights: list[str] = Field(default_factory=list, max_length=6)
    note: str = ""
    cost: float = 0           # things to do that week, for everyone; not the stay, travel or daily meals
    planned_by: Literal["model", "rules"] = "model"


class SpendIdea(BaseModel):
    """A way to use the money the days leave over: a famous dish, a thing the place is known to sell, an
    experience. Found on a web page during planning; price_note is what the page said, never a computed figure."""
    title: str
    kind: Literal["food", "shopping", "experience", "other"] = "other"
    city: str = ""
    why: str = ""
    where: str = ""
    price_note: str = ""
    url: str = ""


class BudgetLine(BaseModel):
    """One row of "Where your money goes": a category of spend, its amount for everyone, and a short note."""
    label: str
    amount: float = 0
    note: str = ""
    kind: Literal["spend", "left", "over"] = "spend"


class Plan(BaseModel):
    label: str = ""           # what sets this option apart: "Easy and close", "Nandi Hills day trip"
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
    day_label: str = ""
    sources: list[str] = Field(default_factory=list)  # where the data came from, in plain words
    people: int = 1
    leave_by: str = ""        # HH:MM to leave home, when we know where home is
    first_leg_min: int = 0
    trip: TripInfo | None = None
    journey: JourneyInfo | None = None   # getting there from the home city, for a trip away
    stay: StayInfo | None = None         # where to stay, for a trip away
    extra_days: list["Plan"] = Field(default_factory=list)   # day two of a weekend away
    overview: list[str] = Field(default_factory=list)  # a longer stay: the dates picked and why, then every place
    weeks: list[WeekPlan] = Field(default_factory=list)   # 16 to 30 days: every week; the first is also day by day
    budget_breakdown: list[BudgetLine] = Field(default_factory=list)   # where the money goes, built from the plan
    spend_ideas: list[SpendIdea] = Field(default_factory=list)   # worth buying or trying there, from web pages
    essentials: float = 0     # a trip away: meals and local rides the stops don't cover, every day, for everyone
    abroad: bool = False      # the trip leaves their home country, so the basics include a local SIM


class Route(BaseModel):
    """The router's verdict on a message (model call 1, with rules as a floor)."""

    safety: Literal["ok", "injection", "prompt_extraction", "secrets", "unsafe"] = "ok"
    scope: Literal["in", "partial", "out"] = "in"
    intent: Literal["plan", "edit", "help", "chat"] = "plan"
    reply: str = ""            # what to say for help, chat, out of scope or unsafe; a one-line note for partial
    edit: str = ""             # the change asked for, in plain words, when intent is edit
    left_out: str = ""         # for partial scope: the part we won't do
    status: str = ""           # one plain line for the loader, written by the model
    context: str = ""          # "same_trip", "new_trip" or "none": whether the trip on screen carries over


PlanRequest.model_rebuild()
