"""Stays of 16 to 30 days are planned week by week, with week 1 day by day; longer asks get the first 30."""

from datetime import date

from app.contracts import PlanRequest
from app.contracts.models import Plan, Preferences, Stop
from app.tools import weeks
from tests.unit.test_agent import final_plan, run


def _plan(n_days: int) -> Plan:
    days = [Plan(title=f"Day {i}", total_cost=1000,
                 stops=[Stop(candidate_id=f"d{i}", title=f"Sight {i}", kind="activity", start="10:00", end="11:00")]) for i in range(1, n_days + 1)]
    first = days[0]
    first.extra_days = days[1:]
    return first


def test_three_weeks_in_bangalore_is_planned_week_by_week(settings, world):
    event = final_plan(run(PlanRequest(text="3 weeks in Bangalore, 60000 budget, we like food, walks and books"),
                           settings, world))
    plan = event["plan"]
    assert len(plan["weeks"]) == 3 and [w["days"] for w in plan["weeks"]] == [7, 7, 7]
    assert 1 + len(plan["extra_days"]) == 7                # week 1 is planned day by day
    assert plan["weeks"][0]["note"] == "Planned day by day below."
    assert any("week by week" in a for a in event["assumptions"])
    assert plan["overview"][0].startswith("Your 21 days:")
    week1 = {s["title"] for d in [plan] + plan["extra_days"] for s in d["stops"]}
    later = [h for w in plan["weeks"][1:] for h in w["highlights"]]
    assert not week1 & set(later) and len(later) == len(set(later))   # no place comes back in a later week


def test_more_than_thirty_days_gets_a_heads_up_and_thirty_days(settings, world):
    event = final_plan(run(PlanRequest(text="2 months in Bangalore, 150000 budget, we like food and walks"), settings, world))
    plan = event["plan"]
    assert any(a.startswith("I can plan up to 30 days for now") for a in event["assumptions"])
    assert sum(w["days"] for w in plan["weeks"]) == 30 and len(plan["weeks"]) == 5
    assert plan["weeks"][-1]["days"] == 2


def test_fifteen_days_stays_day_by_day(settings, world):
    event = final_plan(run(PlanRequest(text="15 days in Bangalore, 45000 budget, we like food, walks and books"), settings, world))
    plan = event["plan"]
    assert plan["weeks"] == [] and 1 + len(plan["extra_days"]) == 15


def test_the_models_weeks_are_held_to_the_rules():
    prefs = Preferences(city="London", total_days=20, weeks=3, days=7, budget=3000, currency="INR")
    start = date(2027, 1, 2)
    week1 = weeks.first_week(_plan(7), "London", start)
    good = {"weeks": [{"week": 2, "title": "Edinburgh food", "base": "Edinburgh",
                       "highlights": ["Sight 1", "Leith market", "Arthur's Seat"], "note": "Train up—easy.", "cost": 9000},
                      {"week": 3, "title": "Lake District walks", "base": "Keswick",
                       "highlights": ["Catbells", "Leith market", "Derwentwater"], "note": "", "cost": 10**9}]}
    out = weeks.from_model(good, prefs, "London", start, week1)
    assert [w.week for w in out] == [2, 3] and out[1].days == 6
    assert "Sight 1" not in out[0].highlights and "Leith market" not in out[1].highlights   # no repeats
    assert "—" not in out[0].note and out[1].cost <= 3000 * 3 * 6
    assert weeks.from_model({"weeks": good["weeks"][:1]}, prefs, "London", start, week1) is None   # a week missing


def test_the_rules_outline_every_week_when_the_model_cannot():
    prefs = Preferences(city="Goa", total_days=17, weeks=3, days=7, budget=2000, currency="INR")
    out = weeks.rule_weeks(_plan(7), prefs, [], "Goa", date(2027, 1, 2))
    assert [w.days for w in out] == [7, 3] and all(w.planned_by == "rules" for w in out)
