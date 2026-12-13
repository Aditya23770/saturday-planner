"""Round 7: quick questions that can't contradict themselves, places planned around what they're known for,
moods to pick from, and plans that run from a few hours to two weeks."""

from app.contracts import PlanRequest
from app.tools.preferences import canonical_question_id
from tests.conftest import FakeLLM
from tests.unit.test_agent import final_plan, run


def _asked(events):
    return next((e["questions"] for e in events if e["type"] == "clarify"), [])


def test_model_question_names_land_on_the_keys_the_planner_reads():
    assert canonical_question_id("spend_range") == "budget"
    assert canonical_question_id("how_long") == "hours"
    assert canonical_question_id("group_size") == "people"
    assert canonical_question_id("whole_day") == "day"      # not "who"
    assert canonical_question_id("vibe") == "vibe"


def test_no_budget_question_when_the_message_already_has_one(settings, world):
    fake = FakeLLM(parse={"city": "Bangalore", "budget": 3000, "ask": [
        {"id": "spend_range", "text": "How much?", "options": ["₹2,000", "₹5,000"]},
        {"id": "vibe", "text": "Calm or lively?", "options": ["Calm", "Lively"]}]})
    events = run(PlanRequest(text="Something fun in Bangalore, 3000"), settings, world, fake)
    ids = [q["id"] for q in _asked(events)]
    assert "budget" not in ids and "spend_range" not in ids


def test_picked_budget_wins_over_the_form_and_the_message(settings, world):
    fake = FakeLLM(parse={"city": "Bangalore", "hours": 4})
    req = PlanRequest(text="Bangalore, 4 hours, around 20000", budget=12000, answers={"budget": "₹5,000"})
    plan = final_plan(run(req, settings, world, fake))
    assert plan["prefs"]["budget"] == 5000
    assert all(o["total_cost"] <= 5000 for o in plan["options"])


def test_the_same_question_is_not_asked_twice(settings, world):
    fake = FakeLLM(parse={"city": "Bangalore", "ask": [
        {"id": "vibe", "text": "Calm or lively?", "options": ["Calm", "Lively"]},
        {"id": "vibe", "text": "Quiet or busy?", "options": ["Quiet", "Busy"]}]})
    events = run(PlanRequest(text="Bangalore this weekend"), settings, world, fake)
    ids = [q["id"] for q in _asked(events)]
    assert len(ids) == len(set(ids))


# ---------- what a place is known for, and when ----------

def test_sunrise_and_sunset_are_worked_out_locally():
    from datetime import date

    from app.tools.sun import times
    t = times(13.37, 77.68, date(2026, 12, 19), 5.5)          # Nandi Hills in December
    assert "06:25" <= t["sunrise"] <= "06:45" and "17:45" <= t["sunset"] <= "18:05"
    london = times(51.5, -0.12, date(2026, 12, 19), 0)
    assert "07:55" <= london["sunrise"] <= "08:10"


def test_a_sunrise_day_trip_starts_at_first_light_worked_back_from_home(settings, world):
    req = PlanRequest(text="Day trip from Bangalore on Saturday to see a sunrise, 5000 budget, 10 hours",
                      answers={"trip": "Day trip, up to 3 hours away"}, moods=["sunrise_views"])
    event = final_plan(run(req, settings, world))
    nandi = next(o for o in event["options"] if o["label"] == "Nandi Hills")
    first = nandi["stops"][0]
    assert first["title"] == "Nandi Hills viewpoint"
    assert "06:00" <= first["start"] <= "06:30"                     # gates open at 6, sunrise around 6:35
    assert "sunrise" in first["timing_note"].lower() and first["speciality"]
    assert nandi["trip"]["leave_at"] < "05:00"                      # 90 minutes' drive before that
    assert "sunrise" in nandi["trip"]["note"]
    assert not [i for i in nandi["issues"] if i["severity"] == "error"]


def test_a_start_time_the_person_chose_is_never_moved_for_a_sunrise(settings, world):
    req = PlanRequest(text="Day trip from Bangalore on Saturday, 5000 budget, 10 hours, leave at 9am",
                      answers={"trip": "Day trip, up to 3 hours away"}, start_time="09:00")
    event = final_plan(run(req, settings, world))
    for option in event["options"]:
        assert option["trip"]["leave_at"] == "09:00"


def test_a_viewpoint_is_moved_to_sunset_when_the_day_covers_it():
    from datetime import date

    from app.contracts import Candidate, Preferences
    from app.tools import planning
    prefs = Preferences(city="Bangalore", budget=3000, hours=5, start_time="14:00", date="2026-12-19",
                        interests=["walks", "food"])
    view = Candidate(id="v", name="Hill View", kind="activity", category="viewpoint", lat=12.97, lon=77.59,
                     duration_min=60, indoor=False, best_time="sunset", speciality="Wide city views.")
    cafe = Candidate(id="c", name="Cafe", kind="food", category="cafe", lat=12.971, lon=77.591, duration_min=60, cost_pp=200)
    museum = Candidate(id="m", name="Museum", kind="activity", category="museum", lat=12.972, lon=77.592, duration_min=90)
    plan = planning.schedule([(view, 60, ""), (cafe, 60, ""), (museum, 90, "")], prefs, "Bangalore")
    from app.tools.sun import times
    out = planning.time_specials(plan, prefs, "Bangalore", times(12.97, 77.59, date(2026, 12, 19), 5.5),
                                 {c.id: c for c in (view, cafe, museum)}, {})
    v = next(s for s in out.stops if s.candidate_id == "v")
    assert v != out.stops[0] and "sunset" in v.timing_note.lower()
    assert v.speciality == "Wide city views."


# ---------- moods ----------

def test_moods_are_a_validated_list_with_descriptions():
    from app.tools import moods
    rows = moods.table()
    assert len(rows) >= 15
    assert all(r["description"] and r["label"] for r in rows)
    assert moods.known(["slow reset", "nope", "SLOW_RESET"]) == ["slow_reset"]


def test_a_tapped_mood_shapes_the_day(settings, world):
    req = PlanRequest(text="Bangalore on Saturday, 3 hours, 1500", moods=["slow_reset"])
    event = final_plan(run(req, settings, world))
    prefs = event["prefs"]
    assert prefs["moods"] == ["slow_reset"]
    assert prefs["energy"] == "low" and prefs["avoid_crowds"]
    assert "walks" in prefs["interests"]


def test_the_model_can_pick_moods_but_only_known_ones(settings, world):
    fake = FakeLLM(parse={"city": "Bangalore", "budget": 2000, "hours": 4, "moods": ["live_music", "made_up"]})
    event = final_plan(run(PlanRequest(text="Bangalore, 4 hours, 2000, want to catch a gig"), settings, world, fake))
    assert event["prefs"]["moods"] == ["live_music"]


# ---------- from a few hours to two weeks ----------

def test_day_counts_are_read_from_plain_words():
    from app.tools.preferences import parse_budget, parse_days
    assert parse_days("5 days in Goa") == 5
    assert parse_days("a week in Lisbon") == 7
    assert parse_days("two weeks in Japan") == 14
    assert parse_days("a month in Bali") == 15 and parse_days("3 weeks") == 15   # capped at a day by day stay
    assert parse_days("a month in Bali", cap=False) == 30 and parse_days("3 weeks", cap=False) == 21
    assert parse_days("2 months in Europe", cap=False) == 60 and parse_days("a fortnight in Goa") == 14
    assert parse_days("4 nights in Ooty") == 5
    assert parse_days("Saturday, 4 hours") is None and parse_days("1 day") is None
    assert parse_budget("two weeks, 2 lakh")[0] == 200000


def test_a_longer_stay_is_planned_day_by_day_without_repeats(settings, world):
    req = PlanRequest(text="3 days in Bangalore, 9000 budget, we like food, walks and books")
    event = final_plan(run(req, settings, world))
    plan = event["plan"]
    assert event["days"] >= 2 and len(event["options"]) == 1
    days = [plan] + plan["extra_days"]
    ids = [s["candidate_id"] for d in days for s in d["stops"] if s["kind"] != "food"]
    assert len(ids) == len(set(ids))                       # no place twice across the stay
    total = sum(d["total_cost"] for d in days)
    assert total <= 9000 and event["budget"] == 9000
    assert all(d["total_cost"] <= 3000 for d in days)      # each day keeps to its share
    assert any("stays and getting there" in a for a in event["assumptions"])


def test_moods_endpoint_lists_every_mood():
    from fastapi.testclient import TestClient

    from app.main import app
    r = TestClient(app).get("/api/moods")
    assert r.status_code == 200
    rows = r.json()["moods"]
    assert len(rows) >= 15 and all(m["id"] and m["label"] and m["description"] for m in rows)
