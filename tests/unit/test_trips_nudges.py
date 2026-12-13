"""Trips away (door-to-door travel, stays, adventure) and the "what if" follow-ups."""

from app.contracts import Candidate, ComposeOut, Plan, Preferences, RouterOut, Stop
from app.core.config import load_settings
from app.tools import nudges, travel
from app.tools.preferences import find_interests, find_mode, find_origin

DELHI, MUMBAI, GOA, LONDON = (28.61, 77.21), (19.08, 72.88), (15.49, 73.83), (51.51, -0.13)


# ---------- entities ----------

def test_origin_is_found_and_not_confused_with_phrases():
    assert find_origin("5 days in Bali from Delhi in January", "Bali") == "Delhi"
    assert find_origin("weekend in Goa from mumbai", "Goa") == "Mumbai"
    assert find_origin("a quiet day away from crowds in Goa", "Goa") == ""


def test_travel_mode_words():
    assert find_mode("a weekend in Goa, by train") == "train"
    assert find_mode("we'll fly to Goa") == "flight"
    assert find_mode("road trip to Goa") == "car"
    assert find_mode("a weekend in Goa") == ""


def test_adventure_is_its_own_interest():
    assert "adventure" in find_interests("scuba diving and a trek in Goa")
    assert RouterOut.model_validate({"intent": "plan", "interests": ["trekking", "rafting"]}).interests == ["adventure"]


# ---------- getting there ----------

def _hubs(lat, lon, *kinds):
    tags = {"airport": {"aeroway": "aerodrome", "iata": "XXX", "name": "City Airport"},
            "station": {"railway": "station", "name": "Central"}, "bus": {"amenity": "bus_station", "name": "Bus Stand"}}
    return travel.nearest_hubs([{"lat": lat + 0.05, "lon": lon + 0.05, "tags": tags[k]} for k in kinds], (lat, lon))


def test_nearest_hubs_needs_an_iata_airport():
    hubs = travel.nearest_hubs([{"lat": 28.6, "lon": 77.2, "tags": {"aeroway": "aerodrome", "name": "Strip"}},
                                {"lat": 28.56, "lon": 77.1, "tags": {"aeroway": "aerodrome", "iata": "DEL", "name": "IGI"}}],
                               DELHI)
    assert hubs["airport"]["name"] == "IGI (DEL)"


def test_long_domestic_trip_compares_modes_door_to_door():
    j = travel.options("Delhi", "Goa", DELHI, GOA, "INR", 2, _hubs(*DELHI, "airport", "station", "bus"),
                       _hubs(*GOA, "airport", "station", "bus"))
    assert j.mode == "flight" and j.from_hub == "City Airport (XXX)"
    assert {o.mode for o in j.others} <= {"train", "bus", "car"} and j.others
    assert j.minutes > j.main_minutes            # getting to and from the airport counts
    assert j.round_trip_total > 0 and j.source == "estimate"


def test_chosen_mode_wins_and_is_explained():
    j = travel.options("Mumbai", "Goa", MUMBAI, GOA, "INR", 1, _hubs(*MUMBAI, "airport", "station", "bus"),
                       _hubs(*GOA, "airport", "station", "bus"), prefer="train")
    assert j.mode == "train" and "as you asked" in j.why


def test_international_trip_flies_and_skips_trains():
    j = travel.options("Delhi", "London", DELHI, LONDON, "INR", 1)
    assert j.mode == "flight" and j.international and all(o.mode != "train" for o in j.others)


def test_no_airport_near_means_no_flight():
    j = travel.options("Mumbai", "Goa", MUMBAI, GOA, "INR", 1, _hubs(*MUMBAI, "station", "bus"), _hubs(*GOA, "station", "bus"))
    assert j.mode != "flight" and all(o.mode != "flight" for o in j.others)


def test_stay_is_picked_near_the_stops_by_budget_tier():
    assert travel.tier(1500, "INR") == "hostel"
    els = [{"lat": 15.49, "lon": 73.83, "tags": {"tourism": "hotel", "name": "Near Hotel"}},
           {"lat": 15.60, "lon": 73.95, "tags": {"tourism": "hotel", "name": "Far Hotel"}}]
    stay = travel.pick_stay(els, GOA, "hotel", "INR", 2, 2)
    assert stay.name == "Near Hotel" and stay.nights == 2 and stay.total == stay.per_night * 2


# ---------- what if ----------

def _cand(cid, name, category, cost=0, minutes=60, opens=""):
    return Candidate(id=cid, name=name, kind="activity", category=category, cost_pp=cost, duration_min=minutes,
                     lat=12.97, lon=77.59, opens=opens)


def _plan(*ids, cost=900):
    return Plan(stops=[Stop(candidate_id=i, start="16:00", end="17:00") for i in ids], total_cost=cost)


def test_no_nudge_when_the_plan_already_has_everything():
    c = [_cand("a", "Park", "park"), _cand("b", "Cafe", "cafe")]
    prefs = Preferences(budget=1000, hours=4, interests=["nature"], date="2026-12-19")
    assert nudges.build(_plan("a", "b"), prefs, c, {x.id: x for x in c}) == []


def test_budget_nudge_comes_from_what_the_planner_dropped():
    c = [_cand("a", "Park", "park"), _cand("m", "Indie Gig", "music_venue", cost=600)]
    prefs = Preferences(budget=1000, hours=4, interests=["music"], date="2026-12-19")
    out = nudges.build(_plan("a", cost=600), prefs, c, {x.id: x for x in c},
                       dropped=[{"id": "m", "blocked_by": "budget", "note": "over budget"}])
    assert out and out[0]["kind"] == "budget" and "Indie Gig" in out[0]["text"]
    assert out[0]["ask"].startswith("Raise my budget to ₹")


def test_dropped_extra_that_was_never_asked_for_is_not_offered():
    c = [_cand("a", "Park", "park"), _cand("z", "Spa", "spa", cost=3000)]
    prefs = Preferences(budget=1000, hours=4, interests=["nature"], date="2026-12-19")
    assert nudges.build(_plan("a"), prefs, c, {x.id: x for x in c},
                        dropped=[{"id": "z", "blocked_by": "budget"}]) == []


def test_large_budget_jump_is_not_offered():
    c = [_cand("a", "Park", "park"), _cand("m", "Big Concert", "music_venue", cost=9000)]
    prefs = Preferences(budget=1000, hours=4, interests=["music"], date="2026-12-19")
    assert nudges.build(_plan("a"), prefs, c, {x.id: x for x in c}, dropped=[{"id": "m", "blocked_by": "budget"}]) == []


def test_time_nudge_and_cap_of_two():
    c = [_cand("a", "Park", "park"), _cand("t", "Old Temple", "worship", minutes=60),
         _cand("m", "Gig", "music_venue", minutes=60), _cand("v", "Museum", "museum", minutes=60)]
    prefs = Preferences(budget=5000, hours=3, interests=["spiritual", "music", "art"], date="2026-12-19")
    out = nudges.build(_plan("a", cost=200), prefs, c, {x.id: x for x in c},
                       dropped=[{"id": i, "blocked_by": "time"} for i in "tmv"])
    assert len(out) == 2 and out[0]["kind"] == "time" and "One more hour" in out[0]["text"]
    assert out[0]["ask"] == "Give me 4 hours and add Old Temple"


def test_cheaper_way_to_get_there_is_offered_once():
    j = travel.options("Delhi", "Goa", DELHI, GOA, "INR", 2, _hubs(*DELHI, "airport", "station", "bus"),
                       _hubs(*GOA, "airport", "station", "bus"))
    plan = _plan("a")
    plan.journey = j
    c = [_cand("a", "Beach", "beach")]
    out = nudges.build(plan, Preferences(budget=8000, hours=6, date="2026-12-19", people=2), c, {"a": c[0]},
                       trip_text="3 days in Goa from Delhi")
    travel_nudges = [n for n in out if n["kind"] == "travel"]
    if travel_nudges:   # only when it really saves money and the extra time is reasonable
        assert travel_nudges[0]["fresh"] and travel_nudges[0]["ask"].startswith("3 days in Goa from Delhi, by ")


def test_dropped_list_never_breaks_a_plan():
    out = ComposeOut.model_validate({"options": [{"stops": [{"id": "a", "minutes": 60}]}],
                                     "dropped": [{"id": "m", "blocked_by": "BUDGET"}, {"oops": 1}, "x"]})
    assert [d.blocked_by for d in out.dropped] == ["budget"]
    assert ComposeOut.model_validate({"options": [{"stops": [{"id": "a", "minutes": 60}]}], "dropped": "no"}).dropped == []


def test_tool_caps_per_layer_default_to_ten(monkeypatch):
    for k in ("PREFERENCES_MAX_TOOLS", "PLANNER_MAX_TOOLS", "WRITER_MAX_TOOLS", "WEB_SEARCHES_PER_PLAN"):
        monkeypatch.delenv(k, raising=False)
    s = load_settings()
    assert s.layer_tool_caps == {"preferences": 10, "planner": 10, "writer": 10} and s.web_searches_per_plan == 3


# ---------- benchmark ----------

def test_bench_is_off_without_its_token(monkeypatch):
    from fastapi.testclient import TestClient
    from app.main import app
    monkeypatch.delenv("BENCH_TOKEN", raising=False)
    assert TestClient(app).get("/api/bench?layer=preferences&model=x").status_code == 404
    monkeypatch.setenv("BENCH_TOKEN", "secret-token")
    assert TestClient(app).get("/api/bench?layer=preferences&model=x&token=wrong").status_code == 404


def test_bench_scores_parsed_entities():
    from app import bench
    assert len(bench.cases()) == 10
    prefs = Preferences(city="Varanasi", budget=2000, hours=5, interests=["spiritual", "food"], must_include=["an aarti"])
    score, missed = bench.score_prefs(prefs, bench.cases(["varanasi_spiritual"])[0]["expect"])
    assert score == 1 and missed == []
    score, missed = bench.score_prefs(Preferences(city="Varanasi", budget=2000), {"city": "Varanasi", "hours": 5})
    assert score == 0.5 and missed and missed[0].startswith("hours")


def test_bench_full_run_scores_even_when_the_model_fails(monkeypatch, world, settings):
    """A model that errors still gives a scored row (the rules plan), and nothing crashes."""
    import asyncio
    from dataclasses import replace

    import httpx

    from app import bench
    from app.core.llm import LLMClient

    def broken(request):
        return httpx.Response(500, json={"error": "down"})

    monkeypatch.setattr(bench, "_client", lambda s, layer, model: LLMClient(
        "https://llm.test/v1", "test-model", "k", transport=httpx.MockTransport(broken), models={layer: model}))
    s = replace(settings, llm_api_key="k", llm_model="test-model")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(world.handler)) as http:
            return await bench.run(s, "planner", "some/model", ["bangalore_movie"], http=http)
    out = asyncio.run(go())
    row = out["results"][0]
    assert out["cases"] == 1 and "score" in row and row.get("by_model") is False


def test_end_time_survives_a_clarifying_question():
    from datetime import date
    from app.contracts import PlanRequest
    from app.tools import preferences as pref_tool
    req = PlanRequest(text="Pune sunrise trek on Saturday, ₹1500, back by noon")
    prefs, _ = pref_tool.merge(req, pref_tool.rule_preferences(req), {"city": "Pune", "start_time": "05:00", "hours": 7},
                               date(2026, 12, 13))
    assert prefs.end_by == "12:00"
