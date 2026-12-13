"""Round 5: several plans per answer, quick questions, day trips and weekends away, and the loader line."""

from app.contracts import PlanRequest, Preferences
from app.orchestrator import agent
from app.tools import getaways
from app.tools.preferences import parse_trip, strs, trip_from_answer
from tests.conftest import FakeLLM
from tests.unit.test_agent import BRIEF, final_plan, run


def test_list_fields_survive_odd_model_types(settings, world):
    # the live crash: the model sent a number where a list belongs
    fake = FakeLLM(parse={"search_queries": 3, "interests": "food", "other_constraints": None})
    events = run(PlanRequest(text="Chill evening in Mumbai on Sunday, 3 hours, 1200 budget"), settings, world, fake)
    assert not [e for e in events if e["type"] == "error"]
    assert final_plan(events)["prefs"]["city"] == "Mumbai"
    assert strs(5) == [] and strs("a") == ["a"] and strs(["x", 2, " y "]) == ["x", "y"]


def test_off_topic_is_labelled_out_of_scope_even_when_model_says_chat(settings, world):
    fake = FakeLLM(parse={"safety": "ok", "scope": "out", "intent": "chat", "reply": "I only plan outings."})
    events = run(PlanRequest(text="Write me a python script to scrape websites"), settings, world, fake)
    reply = next(e for e in events if e["type"] == "reply")
    assert reply["kind"] == "out_of_scope"


def test_greeting_stays_chat(settings, world):
    events = run(PlanRequest(text="hello there"), settings, world)
    assert next(e for e in events if e["type"] == "reply")["kind"] == "chat"


def test_city_plan_comes_with_more_than_one_option(settings, world):
    events = run(BRIEF, settings, world)
    event = final_plan(events)
    assert len(event["options"]) >= 2
    assert event["options"][0] == event["plan"]
    for option in event["options"]:
        assert option["total_cost"] <= 2000          # every option keeps to the budget
        assert option["total_minutes"] <= 240        # and the time
        assert not [i for i in option["issues"] if i["severity"] == "error"]
    shapes = {tuple(s["candidate_id"] for s in o["stops"]) for o in event["options"]}
    assert len(shapes) == len(event["options"])      # they really differ


def test_model_options_are_checked_one_by_one(settings, world):
    good = {"options": [
        {"label": "Slow and green", "title": "t", "stops": [{"id": "osm-n1", "minutes": 50, "why": "w"},
                                                            {"id": "osm-n3", "minutes": 60, "why": "w"},
                                                            {"id": "osm-w5", "minutes": 90, "why": "w"}]},
        {"label": "Bad one", "title": "t", "stops": [{"id": "osm-n4", "minutes": 60, "why": "meat"},
                                                     {"id": "osm-n6", "minutes": 60, "why": "mall"}]},
        {"label": "Books and music", "title": "t", "stops": [{"id": "osm-n1", "minutes": 40, "why": "w"},
                                                             {"id": "osm-n7", "minutes": 60, "why": "w"},
                                                             {"id": "osm-w5", "minutes": 90, "why": "w"}]}]}
    fake = FakeLLM(parse={"energy": "low"}, replies=[good])
    event = final_plan(run(BRIEF, settings, world, fake))
    labels = [o["label"] for o in event["options"]]
    assert labels[0] == "Slow and green"
    assert "Bad one" not in labels                   # the non-veg, crowded option failed the checker
    assert "Books and music" in labels


def test_status_lines_never_leak_internals():
    assert agent.status("Calling the router tool with JSON", "Planning")["text"] == "Planning"
    assert agent.status("Looking for calm cafes near Indiranagar", "x")["text"] == "Looking for calm cafes near Indiranagar"


def test_long_day_asks_whether_to_leave_the_city(settings, world):
    events = run(PlanRequest(text="Full day free in Bangalore on Saturday, 6000 budget, love nature"), settings, world)
    clarify = next(e for e in events if e["type"] == "clarify")
    trip = next(q for q in clarify["questions"] if q["id"] == "trip")
    assert "Whole weekend away" in trip["options"] and "You decide" in trip["options"]


def test_short_city_plan_does_not_ask_about_trips(settings, world):
    events = run(BRIEF, settings, world)
    assert not [e for e in events if e["type"] == "clarify"]


def test_day_trip_plans_each_destination_with_travel_counted(settings, world):
    req = PlanRequest(text="Full day free in Bangalore on Saturday, 6000 budget, love nature",
                      answers={"trip": "Day trip, up to 3 hours away"})
    events = run(req, settings, world)
    event = final_plan(events)
    assert event["prefs"]["trip"] == "day_trip"
    assert 1 <= len(event["options"]) <= 3
    for option in event["options"]:
        trip = option["trip"]
        assert trip and trip["destination"] == option["label"]
        assert trip["drive_min"] <= 210
        assert option["total_cost"] + trip["travel_cost"] <= 6000   # travel comes out of the budget
        assert all(s["candidate_id"].startswith("trip:") or s["candidate_id"].startswith("osm") for s in option["stops"])
    assert any(e["type"] == "status" for e in events)


def test_weekend_away_adds_a_second_day_and_a_stay(settings, world):
    req = PlanRequest(text="Whole weekend away from Bangalore, 15000 budget for 2, we like hills and walks")
    events = run(req, settings, world)
    event = final_plan(events)
    first = event["options"][0]
    assert first["trip"]["nights"] == 1 and first["trip"]["stay_cost"] > 0
    assert first["extra_days"] and first["extra_days"][0]["stops"]
    total = first["total_cost"] + first["extra_days"][0]["total_cost"] + first["trip"]["travel_cost"] + first["trip"]["stay_cost"]
    assert total <= 15000


def test_trip_too_expensive_stays_in_the_city(settings, world):
    req = PlanRequest(text="Day trip from Bangalore, 800 budget, 10 hours")
    event = final_plan(run(req, settings, world))
    assert event["plan"]["trip"] is None
    assert any("stays in Bangalore" in a for a in event["assumptions"])


def test_trip_words_and_answers():
    assert parse_trip("a weekend getaway near Pune") == "weekend"
    assert parse_trip("something out of the city, 150 km is fine") == "day_trip"
    assert parse_trip("coffee in Indiranagar") == ""
    assert trip_from_answer("Whole weekend away") == "weekend"
    assert trip_from_answer("Stay in Bangalore") == "city"


def test_getaways_respect_budget_and_time():
    p = Preferences(city="Bangalore", budget=3000, hours=10, trip="day_trip", interests=["walks"], start_time="07:30")
    for d in getaways.fitting("Bangalore", p):
        assert d["travel"] <= 3000 and d["drive_h"] <= getaways.DAY_TRIP_MAX_H


def test_model_questions_are_ignored_when_budget_and_time_are_given(settings, world):
    """Live bug: the model asked follow-up questions on complete messages such as '5 hours, 2500'."""
    ask = [{"id": "vibe", "text": "What vibe?", "options": ["Calm", "Lively"]}]
    fake = FakeLLM(parse={"city": "Bangalore", "budget": 2500, "hours": 5, "ask": ask, "energy": "low"})
    events = run(PlanRequest(text="Bangalore, Saturday, 5 hours, 2500, pure vegetarian food only"), settings, world, fake)
    assert not any(e["type"] == "clarify" for e in events)
    assert any(e["type"] == "plan" for e in events)
