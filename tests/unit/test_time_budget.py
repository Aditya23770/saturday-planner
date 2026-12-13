"""A slow model call can't outlive the planner's deadline, the server limit leaves room for the request
budget, and an unknown trip label no longer breaks the preferences reply."""

import asyncio
import json
import pathlib
import time

from app.agents import planner
from app.contracts import Candidate, Preferences
from app.contracts.tool_io import RouterOut
from app.core.config import load_settings


class SlowLLM:
    async def chat_text(self, messages, max_tokens=700, temperature=0.3, label=""):
        await asyncio.sleep(30)
        return "never"


def test_slow_planner_call_ends_at_the_deadline():
    prefs = Preferences(budget=2000, hours=4, interests=["food"])
    cands = [Candidate(id="a", name="Cafe A", kind="food", category="cafe", cost_pp=200, duration_min=60,
                       lat=12.97, lon=77.59)]

    async def go():
        out = []
        async for item in planner.run(SlowLLM(), prefs, cands, {}, "Bangalore", deadline=time.perf_counter() + 3.5):
            out.append(item)
        return out

    t0 = time.perf_counter()
    items = asyncio.run(go())
    assert time.perf_counter() - t0 < 6
    assert items[-1] == ("final", None)
    assert any("took too long" in json.dumps(i, default=str).lower() for i in items)


def test_server_limit_leaves_room_for_the_budget():
    limit = json.loads(pathlib.Path("vercel.json").read_text())["functions"]["api/index.py"]["maxDuration"]
    s = load_settings()
    assert limit == 300
    assert s.total_seconds + 30 <= limit
    assert s.planner_seconds + s.writer_seconds <= s.total_seconds


def test_unknown_trip_label_is_dropped_not_broken():
    assert RouterOut.model_validate({"trip": "week"}).trip is None
    assert RouterOut.model_validate({"trip": "Weekend"}).trip == "weekend"
    assert RouterOut.model_validate({"trip": "day_trip"}).trip == "day_trip"


def test_unsure_budget_is_read_and_defaults_by_place():
    from app.contracts import Preferences
    from app.tools.preferences import BUDGET_UNSURE, default_budget, unsure_of_budget
    assert unsure_of_budget("weekend in Goa, no idea about the budget")
    assert unsure_of_budget("not sure how much to spend")
    assert not unsure_of_budget("Pune saturday under 3000")
    assert BUDGET_UNSURE
    home = Preferences(city="Goa", plan_type="trip_away", days=3, people=2, currency="INR")
    abroad = Preferences(city="Kuala Lumpur", country="Malaysia", plan_type="trip_away", days=3, people=2, currency="INR")
    assert default_budget(abroad) > default_budget(home) > 0
    outing = Preferences(city="Bangalore", people=3, currency="INR")
    assert default_budget(outing) == 6000


def test_long_stay_uses_the_planners_days_and_plans_every_day():
    from datetime import date, timedelta
    from app.contracts import Candidate, Preferences
    from app.orchestrator import agent
    from app.tools import planning
    cands = [Candidate(id=f"p{i}", name=f"Place {i}", kind="food" if i % 2 else "activity",
                       category="restaurant" if i % 2 else "museum", lat=3.14 + i / 1000, lon=101.69, cost_pp=200)
             for i in range(30)]
    by_id = {c.id: c for c in cands}
    prefs = Preferences(city="Kuala Lumpur", budget=5000, currency="INR", hours=8, start_time="10:00",
                        days=7, trip="city", interests=["food", "history"], date="2027-02-06")
    first = planning.finish(planning.schedule([(by_id["p0"], 90, ""), (by_id["p1"], 60, "")], prefs, "Kuala Lumpur"), {})
    first.composed_by = "model"
    days = [date(2027, 2, 6) + timedelta(days=i) for i in range(7)]
    model_days = [{"title": "Day 2", "stops": [{"id": "p2", "minutes": 120}, {"id": "p3", "minutes": 60}]},
                  {"title": "Day 3", "stops": [{"id": "p4", "minutes": 120}, {"id": "p5", "minutes": 60}]}]
    extra = agent._more_days(first, prefs, cands, by_id, {}, days, "Kuala Lumpur", {"lat": 3.14, "lon": 101.69},
                             model_days=model_days)
    assert [s.candidate_id for s in extra[0].stops] == ["p2", "p3"]
    assert len(extra) == 6          # every day asked for is planned: the model's two, then the rules' lighter days
    first.extra_days = extra
    lines = agent._trip_overview(first, prefs.model_copy(update={"assumptions": ["You gave a month, not dates"]}), days, {})
    assert lines[0].startswith("Your 7 days: Sat 6 Feb to Fri 12 Feb")
    assert not any("fit well in" in x for x in lines) and "Place 2" in lines[1]
    # a 3-day trip is always planned in full, even when the planner sends fewer days
    short = prefs.model_copy(update={"days": 3})
    extra = agent._more_days(first, short, cands, by_id, {}, days[:3], "Kuala Lumpur", {"lat": 3.14, "lon": 101.69},
                             model_days=model_days[:1])
    assert len(extra) == 2 and [s.candidate_id for s in extra[0].stops] == ["p2", "p3"]
    assert agent.places_radius(3500, 1) == 3500 and agent.places_radius(3500, 7) == 14000


def test_priced_activities_become_places():
    from app.contracts.tool_io import ResearchOut
    from app.tools import research
    notes = ResearchOut(prices=[
        {"label": "Genting SkyWorlds theme park ticket", "amount": 166, "currency": "MYR", "per": "ticket",
         "url": "https://example.com/a", "amount_inr": 3676},
        {"label": "Budget hotel (Leo Express)", "amount": 11, "currency": "USD", "per": "night",
         "url": "https://example.com/b", "amount_inr": 1016}])
    out = research.activity_candidates(notes, "INR", set())
    assert len(out) == 1 and "adventure" in out[0].tags and out[0].duration_min == 240



def test_sim_only_when_leaving_home_country_and_one_person_by_default():
    from datetime import date
    from app.contracts.models import PlanRequest
    from app.tools import preferences as pt
    today = date(2026, 12, 13)
    req = PlanRequest(text="plan a Malaysia trip for a week in Feb from Bangalore under 80k")
    away, _ = pt.merge(req, pt.rule_preferences(req), {"country": "Malaysia", "city": "Kuala Lumpur",
                                                       "origin": "Bangalore", "days": 7}, today)
    assert away.abroad and away.people == 1
    req = PlanRequest(text="plan my 3 days pondicherry trip from Bangalore")
    home, _ = pt.merge(req, pt.rule_preferences(req), {"city": "Pondicherry", "origin": "Bangalore", "days": 3}, today)
    assert not home.abroad and home.people == 1


def test_saying_no_budget_in_the_message_means_no_budget_question():
    from app.tools.preferences import unsure_of_budget
    for said in ["I don't have any budget", "no budget, just plan it", "plan Goa, budget is flexible",
                 "money is no issue", "I have no fixed budget", "no idea about budget", "any budget works",
                 "plan it whatever it costs", "without a budget in mind", "budget not an issue"]:
        assert unsure_of_budget(said), said
    for said in ["low budget trip to Goa", "on a budget", "budget 5000", "find a no budget hotel nearby",
                 "a budget friendly plan", "plan Goa under 20k"]:
        assert not unsure_of_budget(said), said


def test_no_budget_in_the_message_skips_both_budget_questions():
    from datetime import date
    from app.contracts.models import PlanRequest
    from app.tools import preferences as pt
    text = "plan my 3 days pondicherry trip from Bangalore, I don't have any budget"
    req = PlanRequest(text=text)
    model = {"city": "Pondicherry", "origin": "Bangalore", "days": 3,
             "ask": [{"id": "budget", "text": "How much to spend?", "options": ["5000", "10000"]}]}
    prefs, qs = pt.merge(req, pt.rule_preferences(req), model, date(2026, 12, 13))
    assert not any(q.id == "budget" for q in qs)
    assert not any(q.id == "budget" for q in pt.quick_questions(req, prefs, model))


def test_holidays_and_asking_for_the_days_again():
    from datetime import date
    from app.contracts.models import PlanRequest
    from app.tools import preferences as pt
    today = date(2026, 12, 13)
    assert pt.parse_day("trip for new year eve", today) == date(2026, 12, 31)
    assert pt.parse_day("over christmas", today) == date(2026, 12, 25)
    assert pt.parse_day("on new year's day", today) == date(2027, 1, 1)
    req = PlanRequest(text="plan a Pondicherry trip from Bangalore for 3 days for the New year eve, I have no budget")
    prefs, asks = pt.merge(req, pt.rule_preferences(req), {"city": "Pondicherry", "origin": "Bangalore", "days": 3}, today)
    # no interests for a 3-day stay: one question about what they enjoy, and no budget question ("no budget")
    assert [q.id for q in asks] == ["interests"] and "3 days" in asks[0].text
    req = req.model_copy(update={"answers": {"interests": "Beaches"}})
    prefs, asks = pt.merge(req, pt.rule_preferences(req), {"city": "Pondicherry", "origin": "Bangalore", "days": 3}, today)
    assert not asks and "beach" in prefs.interests
    assert prefs.date == "2026-12-30" and prefs.days == 3
    assert any("New Year's Eve falls on day 2" in a for a in prefs.assumptions)
    assert pt.parse_day("night market 7 to 11 pm", today) is None


def test_date_words_resolve_to_real_dates():
    from datetime import date
    from app.contracts.models import PlanRequest
    from app.tools import preferences as pt
    t = date(2026, 12, 13)
    want = {"31/12": date(2026, 12, 31), "31-12-2026": date(2026, 12, 31), "31.12.2026": date(2026, 12, 31),
            "12/31": date(2026, 12, 31), "in 10 days": date(2026, 12, 23), "after two weeks": date(2026, 12, 27),
            "mid feb": date(2027, 2, 13), "first week of feb": date(2027, 2, 6), "end of january": date(2027, 1, 30),
            "next month": date(2027, 1, 2), "republic day": date(2027, 1, 26), "valentines day": date(2027, 2, 14),
            "16th to 18th january": date(2027, 1, 16), "between 5 and 8 feb": date(2027, 2, 5),
            "jan 16-18": date(2027, 1, 16), "dec 30 to jan 1": date(2026, 12, 30), "2nd jan": date(2027, 1, 2)}
    for said, day in want.items():
        assert pt.parse_day(said, t) == day, said
    for said in ["2-3 days", "start at 10.30", "24/7 open", "for 3 days"]:
        assert pt.parse_day(said, t) is None, said
    req = PlanRequest(text="Goa trip from Bangalore, 16th to 18th january")
    prefs, _ = pt.merge(req, pt.rule_preferences(req), {"city": "Goa", "origin": "Bangalore"}, t)
    assert prefs.date == "2027-01-16" and prefs.days == 3
