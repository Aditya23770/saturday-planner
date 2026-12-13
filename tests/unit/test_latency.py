"""Latency fixes: the complexity budget, places the checker can only reject, and one map search per findNearby.

Each test here pins a cause seen in the production logs of 13 Dec: a Chennai plan that redrafted three times over
crowded markets and fell back to rules after 55 s, a Bangalore evening plan that picked a bookshop shut for the
evening, and a findNearby call that ran the same cafe and restaurant lookups three times.
"""

import asyncio
import json
from dataclasses import replace

import httpx

from app.contracts import Candidate, Plan, Preferences, Stop
from app.contracts.tool_io import RouterOut
from app.core import budget
from app.core.llm import LLMClient
from app.orchestrator.agent import usable_places
from app.tools import hours, places, planning


def _c(cid, name, cat, kind="activity", crowded=False, hours_spec="", cost=100):
    return Candidate(id=cid, name=name, kind=kind, category=cat, cost_pp=cost, duration_min=60,
                     lat=13.08, lon=80.27, crowded=crowded, hours=hours_spec)


# ---------- complexity budget ----------

def test_the_router_reads_complexity():
    assert RouterOut.model_validate({"complexity": "Simple"}).complexity == "simple"
    assert RouterOut.model_validate({"complexity": ""}).complexity is None


def test_trips_are_always_complex_whatever_the_router_says():
    assert budget.classify(Preferences(days=3), said="simple") == "complex"
    assert budget.classify(Preferences(route=["Pondicherry"]), said="simple") == "complex"
    assert budget.classify(Preferences(plan_type="trip_away"), said="standard") == "complex"
    assert budget.classify(Preferences(), said="simple", long_stay=True) == "complex"


def test_a_hard_limit_is_never_simple():
    assert budget.classify(Preferences(avoid_crowds=True), said="simple") == "standard"
    assert budget.classify(Preferences(vegetarian=True), said="") == "standard"


def test_without_a_reading_the_code_decides():
    assert budget.classify(Preferences(hours=3, interests=["food"])) == "simple"
    assert budget.classify(Preferences(hours=4, interests=["food", "walks", "art"])) == "standard"
    assert budget.classify(Preferences(hours=3), is_edit=True) == "simple"


def test_budgets_fit_a_minute_and_never_loosen_the_environment(settings):
    s = replace(settings, total_seconds=150, planner_seconds=90, writer_seconds=45, planner_max_tools=6,
                planner_retries=2, web_searches_per_plan=3)
    simple, standard, complex_ = (budget.for_level(level, s) for level in ("simple", "standard", "complex"))
    assert simple.total_s <= 45 and standard.total_s <= 60
    assert simple.effort == "low" and standard.effort is None
    assert simple.max_tools <= standard.max_tools <= complex_.max_tools == 6
    assert simple.retries == standard.retries == complex_.retries == 2   # redrafts stay as set
    assert (complex_.total_s, complex_.planner_s, complex_.writer_s, complex_.searches) == (150, 90, 45, 3)
    tight = replace(s, total_seconds=30, planner_seconds=10, planner_max_tools=1)
    for level in budget.LEVELS:
        b = budget.for_level(level, tight)
        assert b.total_s <= 30 and b.planner_s <= 10 and b.max_tools <= 1


def test_a_planner_call_can_lower_its_effort():
    seen = []

    def handler(request):
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "<final>{}</final>"}}]})

    llm = LLMClient("https://llm.test/v1", "m", "k", transport=httpx.MockTransport(handler),
                    efforts={"planner": "medium"}, reasoning_tokens={"planner": 1000})
    asyncio.run(llm.chat_text([{"role": "user", "content": "x"}], max_tokens=500, label="plan", effort="low"))
    asyncio.run(llm.chat_text([{"role": "user", "content": "x"}], max_tokens=500, label="plan"))
    assert (seen[0]["reasoning_effort"], seen[0]["max_tokens"]) == ("low", 500)
    assert (seen[1]["reasoning_effort"], seen[1]["max_tokens"]) == ("medium", 1500)


# ---------- places the checker can only reject ----------

def test_open_minutes_counts_the_overlap():
    assert hours.open_minutes("Mo-Su 11:00-19:00", 5, 21 * 60, 23 * 60) == 0
    assert hours.open_minutes("Mo-Su 11:00-19:00", 5, 18 * 60, 21 * 60) == 60
    assert hours.open_minutes("", 5, 0, 60) is None


def test_a_crowded_place_or_one_shut_all_evening_is_ruled_out():
    quiet = Preferences(avoid_crowds=True, start_time="21:00", hours=3)
    window = planning.plan_window(quiet)
    assert window == (21 * 60, 24 * 60)
    assert planning.ruled_out(_c("m", "Market", "market", crowded=True), quiet, 5, window) == "crowded"
    assert planning.ruled_out(_c("b", "Bookshop", "books", hours_spec="Mo-Su 11:00-19:00"), quiet, 5, window) == "closed"
    assert planning.ruled_out(_c("p", "Pub", "pub", hours_spec="Mo-Su 18:00-01:00"), quiet, 5, window) == ""
    assert planning.ruled_out(_c("m", "Market", "market", crowded=True), Preferences(), 5, None) == ""


def test_planned_places_stay_and_a_thin_list_is_left_alone():
    prefs = Preferences(avoid_crowds=True, start_time="10:00", hours=4)
    cands = [_c("a", "Market", "market", crowded=True), _c("b", "Museum", "museum"), _c("c", "Park", "park"),
             _c("d", "Gallery", "gallery"), _c("e", "Cafe", "cafe", kind="food"), _c("f", "Mall", "mall", crowded=True)]
    assert [c.id for c in usable_places(cands, prefs, False)] == ["b", "c", "d", "e"]
    assert "f" in [c.id for c in usable_places(cands, prefs, False, keep={"f"})]      # already on screen
    assert "a" in [c.id for c in usable_places(cands, prefs, False, keep={"market"})]  # a kept day, by name
    thin = cands[:2]
    assert usable_places(thin, prefs, False) == thin   # too little left: the checker says what is missing


def test_an_interest_only_crowded_places_cover_is_not_an_error():
    # Chennai: shopping was asked for, every market was crowded, and the check kept demanding one
    prefs = Preferences(budget=3000, hours=4, interests=["shopping", "walks"], avoid_crowds=True, start_time="10:00")
    cands = {c.id: c for c in [_c("mkt", "Burma Bazaar", "market", crowded=True), _c("park", "Park", "park"),
                               _c("caf", "Cafe", "cafe", kind="food")]}
    plan = Plan(stops=[Stop(candidate_id="park", title="Park", start="10:00", end="11:00", kind="activity"),
                       Stop(candidate_id="caf", title="Cafe", start="11:10", end="12:10", kind="food")],
                total_cost=200, total_minutes=130)
    issues = planning.validate(plan, prefs, cands, {})
    assert not [i for i in issues if i.code == "missing_interest"]


# ---------- one map search per findNearby ----------

def test_find_nearby_for_several_kinds_is_one_search_without_food_padding(monkeypatch):
    from app.tools import explore
    asked = []

    def handler(request):
        q = request.url.params.get("q")
        asked.append(q)
        key, value = q.strip("[]").split("=")
        return httpx.Response(200, json=[{"osm_type": "node", "osm_id": len(asked), "lat": "13.08", "lon": "80.27",
                                          "category": key, "type": value, "name": f"Place {len(asked)}"}])

    async def no_wait(_):
        return None
    monkeypatch.setattr(places, "_OVERPASS_DOWN_UNTIL", 10**12)   # Overpass down: Nominatim answers
    monkeypatch.setattr(places.asyncio, "sleep", no_wait)
    kit = explore.Kit(http=httpx.AsyncClient(transport=httpx.MockTransport(handler)), city="Chennai", lat=13.08,
                      lon=80.27, currency="INR", firecrawl_key="", timeout=9)
    found = asyncio.run(explore.find_nearby_many(kit, ["wellness", "books", "shopping"], 8, False, set()))
    assert set(found) == {"wellness", "books", "shopping"}
    assert asked == ["[leisure=spa]", "[shop=books]", "[amenity=marketplace]"]   # once each, no cafes or restaurants


# ---------- a city abroad asked for from a shared position ----------

def test_a_city_abroad_is_not_read_as_a_neighbourhood_of_where_you_are(settings, world):
    # preview log, 13 Dec: "Bangkok" asked from a phone in Bangalore was looked up as "Bangkok, Bangalore",
    # matched a place in Bangalore, and the plan crashed on a field Preferences did not have
    from tests.unit.test_agent import run

    class Near:
        def handler(self, request):
            if request.url.host == "nominatim.openstreetmap.org" and request.url.params.get("q") == "Bangkok, Bangalore":
                return httpx.Response(200, json=[{"lat": "12.97", "lon": "77.60"}])
            return world.handler(request)

    from app.contracts import PlanRequest
    events = run(PlanRequest(text="5 hours in Bangkok this Saturday, 3000 budget, food and temples", city="Bangkok",
                             lat=12.97, lon=77.59), settings, Near())
    assert not [e for e in events if e["type"] == "error"]
    located = next(e for e in events if e["type"] == "step" and e["id"] == "locate" and e["status"] == "done")
    lat, lon = (float(x) for x in located["detail"].split(","))
    assert lat > 13.5 and lon > 100, located["detail"]      # Bangkok, not a street in Bangalore
    assert any(e["type"] == "plan" for e in events)

def test_a_neighbourhood_keeps_its_name():
    assert Preferences(area="HSR").area == "HSR"
