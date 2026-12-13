from datetime import date, datetime, timezone

from app.contracts import PlanRequest
from app.core.llm import extract_json
from app.tools.preferences import (
    merge,
    parse_budget,
    parse_hours,
    parse_start,
    rule_preferences,
)
from app.tools.weather import plan_date, summarise

TODAY = date(2026, 12, 13)


def test_free_text_rules():
    p = rule_preferences(PlanRequest(text="In Bengaluru, tired, ₹1,500, 3 hrs after 5, veg food and a quiet walk"))
    assert p.city == "Bangalore" and p.budget == 1500 and p.hours == 3 and p.start_time == "17:00"
    assert p.energy == "low" and p.vegetarian and p.avoid_crowds
    assert set(p.interests) >= {"food", "walks"}


def test_budget_forms():
    assert parse_budget("budget 2k") == (2000, None)
    assert parse_budget("rs 800") == (800, "INR")
    assert parse_budget("$60 tops") == (60, "USD")
    assert parse_budget("no money talk") == (None, None)


def test_hours_and_start():
    assert parse_hours("half day") == 5
    assert parse_hours("90 mins") == 1.5
    assert parse_start("from 4pm") == "16:00"
    assert parse_start("morning please") == "09:00"


def test_structured_beats_model_and_model_cannot_invent_city():
    req = PlanRequest(city="Mumbai", budget=900, available_time="2 hours", interests=["food"])
    prefs, q = merge(req, rule_preferences(req), {"city": "Pune", "budget": 5000, "hours": 9}, TODAY)
    assert (prefs.city, prefs.budget, prefs.hours) == ("Mumbai", 900, 2) and not q


def test_defaults_become_visible_assumptions():
    req = PlanRequest(text="something fun in Pune with $ no idea", budget=1000)
    _, q = merge(req, rule_preferences(req), None, TODAY)
    assert [x.id for x in q] == ["hours"]          # time is a must-have, so it is asked first
    req = PlanRequest(text="something fun in Pune with $ no idea", budget=1000, answers={"hours": "not sure"})
    prefs, q = merge(req, rule_preferences(req), None, TODAY)
    assert not q and prefs.hours == 4 and any("4 hours" in a for a in prefs.assumptions)


def test_extract_json_tolerates_wrappers():
    assert extract_json('<think>hmm</think>```json\n{"a": 1}\n```') == {"a": 1}
    assert extract_json('Sure! {"a": 2} done') == {"a": 2}


def test_plan_date_is_saturday():
    friday_night = datetime(2026, 12, 11, 18, 0, tzinfo=timezone.utc)
    assert plan_date(5.5, friday_night).isoformat() == "2026-12-12"
    saturday_late = datetime(2026, 12, 12, 17, 0, tzinfo=timezone.utc)  # 22:30 IST
    assert plan_date(5.5, saturday_late).isoformat() == "2026-12-19"


def test_weather_summary_flags_rain():
    hours = [{"hour": h, "temp": 24, "rain_prob": 80 if h in (17, 18) else 5, "code": 61 if h in (17, 18) else 1}
             for h in range(24)]
    s = summarise({"date": "2026-12-12", "hours": hours}, 16, 4)
    assert s["rain_risk"] == "high" and s["rainy_hours"] == [17, 18]
