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


def _located(events):
    done = next(e for e in events if e["type"] == "step" and e["id"] == "locate" and e["status"] in ("done", "failed"))
    return done["detail"]


def test_the_model_names_the_neighbourhood_and_the_map_searches_there(settings, world):
    from tests.conftest import FakeLLM
    from tests.unit.test_agent import run
    from app.contracts import PlanRequest

    class Map:
        def handler(self, request):
            if request.url.host == "nominatim.openstreetmap.org" and request.url.params.get("q") == "HSR Layout, Bangalore":
                return httpx.Response(200, json=[{"lat": "12.91", "lon": "77.64"}])
            return world.handler(request)

    fake = FakeLLM(parse={"city": "Bangalore", "area": "HSR Layout", "hours": 4, "budget": 2000, "interests": ["food"],
                          "search_queries": []})
    events = run(PlanRequest(text="4 hours around HSR Layout this Saturday, food", city=""), settings, Map(), fake)
    assert _located(events) == "12.910, 77.640"
    assert next(e for e in events if e["type"] == "prefs")["prefs"]["area"] == "HSR Layout"


def test_a_city_the_model_read_is_never_turned_into_a_neighbourhood(settings, world):
    from tests.conftest import FakeLLM
    from tests.unit.test_agent import run
    from app.contracts import PlanRequest

    asked = []

    class Map:
        def handler(self, request):
            if request.url.host == "nominatim.openstreetmap.org":
                asked.append(request.url.params.get("q"))
            return world.handler(request)

    fake = FakeLLM(parse={"city": "Lonavala", "hours": 5, "budget": 2000, "interests": ["walks"], "search_queries": []})
    run(PlanRequest(text="5 hours in Lonavala this Saturday", city="", lat=12.97, lon=77.59), settings, Map(), fake)
    assert not [q for q in asked if q and q.endswith(", Bangalore")]


def test_an_area_the_map_cannot_place_falls_back_to_the_city_centre(settings, world):
    from tests.conftest import FakeLLM
    from tests.unit.test_agent import run
    from app.contracts import PlanRequest

    class Map:
        def handler(self, request):
            if request.url.host == "nominatim.openstreetmap.org" and "Nowhere Nagar" in (request.url.params.get("q") or ""):
                raise httpx.ConnectError("down")
            return world.handler(request)

    fake = FakeLLM(parse={"city": "Bangalore", "area": "Nowhere Nagar", "hours": 4, "budget": 2000, "interests": ["food"],
                          "search_queries": []})
    events = run(PlanRequest(text="4 hours in Nowhere Nagar this Saturday, food"), settings, Map(), fake)
    assert not [e for e in events if e["type"] == "error"]
    assert any(e["type"] == "plan" for e in events)


# ---------- a tool told an argument name it does not have ----------

def test_a_wrong_argument_name_is_named_back_to_the_model():
    from app.agents.planner import Toolbox
    box = Toolbox.__new__(Toolbox)
    box.kit, box.store = None, None

    def getFoodOptions(max_price=None, **_):
        return "3 places"
    box.getFoodOptions = getFoodOptions
    out = asyncio.run(box.call("getFoodOptions", {"max_cost": 400}))
    assert out.startswith("3 places")
    assert "'max_cost'" in out and "takes: max_price" in out
    assert "Note" not in asyncio.run(box.call("getFoodOptions", {"max_price": 400}))


def test_every_planner_tool_lists_the_arguments_its_prompt_shows():
    # the prompt's example arguments must all be real argument names, or the model is taught a wrong one
    import re
    from app import prompts
    from app.agents.planner import TOOLS, Toolbox, _arguments
    text = prompts.load("planner") if hasattr(prompts, "load") else open("app/prompts/planner.txt").read()
    for name in TOOLS:
        line = next(ln for ln in text.splitlines() if ln.startswith(f"- {name} "))
        shown = set(re.findall(r'\{"(\w+)"', line)) | set(re.findall(r', "(\w+)":', line.split(" : ")[0]))
        assert shown <= _arguments(getattr(Toolbox, name)) | {"id", "minutes", "amount", "from"}, (name, shown)


# ---------- the planner going back on a misread of the first step ----------

def test_a_correction_backed_by_the_users_words_is_taken():
    prefs = Preferences(budget=3000, people=2)
    done = planning.apply_corrections(prefs, [{"field": "budget", "value": 30000, "said": "Budget 30K"}],
                                      "Saturday in Pune, budget 30k for 2 of us")
    assert done == ["budget=30000.0"] and prefs.budget == 30000
    assert any("30K" in a for a in prefs.assumptions)


def test_a_correction_the_words_do_not_back_is_ignored():
    prefs = Preferences(budget=3000)
    assert planning.apply_corrections(prefs, [{"field": "budget", "value": 9000, "said": "9k"}], "budget 3000") == []
    assert prefs.budget == 3000


def test_a_correction_never_loosens_a_limit():
    prefs = Preferences(vegetarian=True, avoid_crowds=False)
    words = "veg food, not vegetarian strictly, avoid crowds please"
    done = planning.apply_corrections(prefs, [{"field": "vegetarian", "value": False, "said": "not vegetarian"},
                                              {"field": "avoid_crowds", "value": True, "said": "avoid crowds"},
                                              {"field": "hours", "value": 400, "said": "veg food"}], words)
    assert done == ["avoid_crowds=True"]
    assert prefs.vegetarian and prefs.avoid_crowds and prefs.hours == 0


def test_the_planner_sees_the_users_words_and_its_fix_reaches_the_check(settings, world):
    from tests.conftest import FakeLLM
    from tests.unit.test_agent import run
    from app.contracts import PlanRequest
    words = "4 hours in Bangalore this Saturday, 2000 budget, walks, somewhere away from the rush"
    final = {"options": [{"label": "A", "stops": [{"id": "osm-n1", "minutes": 60, "why": "Fits."},
                                                  {"id": "osm-n2", "minutes": 60, "why": "Fits."}]}],
             "corrections": [{"field": "avoid_crowds", "value": True, "said": "away from the rush"}]}
    fake = FakeLLM(parse={"city": "Bangalore", "budget": 2000, "hours": 4, "interests": ["walks"], "search_queries": []},
                   replies=[final, final, final])
    events = run(PlanRequest(text=words), settings, world, fake)
    assert next(e for e in events if e["type"] == "prefs")["prefs"]["avoid_crowds"] is False   # the first step missed it
    assert any("away from the rush" in seen for seen in fake.planner_seen)   # the planner got the user's words
    step = [e for e in events if e["type"] == "step" and e["id"] == "correct"]
    assert step and "no crowds" in step[0]["detail"]


def test_a_correction_row_that_makes_no_sense_never_breaks_the_plan():
    from app.contracts.tool_io import ComposeOut
    out = ComposeOut.model_validate({"stops": [{"id": "x", "minutes": 60}],
                                     "corrections": [{"field": "city", "value": "Goa", "said": "goa"}, "junk",
                                                     {"field": "hours", "value": 5, "said": "5 hours"}]})
    assert [c.field for c in out.corrections] == ["hours"]


def test_a_web_search_gets_its_own_longer_time_limit_from_the_env(monkeypatch):
    # a planner web search reads its pages too, so 8 seconds cut it off; it now gets WEB_SEARCH_TIMEOUT_S (60)
    import httpx as _httpx
    from app.core.config import load_settings
    from app.tools import explore as _explore
    seen = []

    def handler(req):
        seen.append((req.extensions.get("timeout", {}).get("read"), json.loads(req.content).get("timeout")))
        return _httpx.Response(200, json={"data": {"web": []}})
    kit = _explore.Kit(http=_httpx.AsyncClient(transport=_httpx.MockTransport(handler)), city="Bangkok",
                       lat=13.75, lon=100.5, currency="INR", firecrawl_key="k", searches_left=1)
    asyncio.run(_explore.search_web(kit, "adventure sports"))
    assert kit.timeout == 8.0 and seen == [(60.0, 59000)]
    monkeypatch.setenv("WEB_SEARCH_TIMEOUT_S", "45")
    assert load_settings().web_search_timeout_s == 45
    monkeypatch.setenv("WEB_SEARCH_TIMEOUT_S", "500")
    assert load_settings().web_search_timeout_s == 60


def test_a_long_silent_step_sends_pings_without_cancelling_the_work():
    # a model call that sends nothing for a long time used to leave the stream silent, and the browser dropped it
    from app.main import _keep_alive

    async def slow():
        yield {"type": "step", "n": 1}
        await asyncio.sleep(0.35)          # the planner thinking
        yield {"type": "plan", "n": 2}

    async def collect():
        return [e async for e in _keep_alive(slow(), 0.1)]
    out = asyncio.run(collect())
    assert out[0] == {"type": "step", "n": 1} and out[-1] == {"type": "plan", "n": 2}
    assert out.count(None) >= 2   # pings while waiting, and the slow step still finished


def test_ooty_is_found_from_our_own_list_with_no_lookup():
    from app.tools import geo

    def handler(req):
        raise AssertionError("no lookup should be made for a town on our list")
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    got = asyncio.run(geo.geocode("Ooty", http))
    assert got and abs(got["lat"] - 11.41) < 0.1 and abs(got["lon"] - 76.69) < 0.1


def test_a_refused_map_lookup_falls_back_to_open_meteo():
    # Nominatim's free server answered 629 (too many requests) and the plan said "Could not find Ooty"
    from app.tools import geo

    def handler(req):
        if req.url.host == "nominatim.openstreetmap.org":
            return httpx.Response(629)
        assert req.url.params["name"] == "Kodaikanal"
        return httpx.Response(200, json={"results": [{"latitude": 10.23, "longitude": 77.49}]})
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    got = asyncio.run(geo.geocode("Kodaikanal", http))
    assert got == {"name": "Kodaikanal", "lat": 10.23, "lon": 77.49, "source": "open-meteo"}


def test_when_every_map_lookup_fails_it_says_busy_not_unknown():
    import pytest

    from app.tools import geo

    def handler(req):
        return httpx.Response(629 if "nominatim" in req.url.host else 503)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(geo.MapBusy):
        asyncio.run(geo.geocode("Kodaikanal", http))

    def empty(req):   # a place neither service knows is still "not found"
        return httpx.Response(200, json=[] if "nominatim" in req.url.host else {"results": []})
    assert asyncio.run(geo.geocode("Nowhereville", httpx.AsyncClient(transport=httpx.MockTransport(empty)))) is None
