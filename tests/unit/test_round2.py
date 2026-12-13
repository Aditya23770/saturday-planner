from datetime import date

from app.contracts import PlanRequest
from app.tools.preferences import parse_range
from app.tools.weather import score_day
from tests.unit.test_agent import final_plan, run

SUN = date(2026, 12, 13)
THU = date(2026, 12, 10)


def iso(days):
    return [d.isoformat() for d in days]


def test_ranges():
    assert iso(parse_range("this weekend", THU)) == ["2026-12-12", "2026-12-13"]
    assert iso(parse_range("next weekend", SUN)) == ["2026-12-19", "2026-12-20"]
    assert iso(parse_range("sat or sun", THU)) == ["2026-12-12", "2026-12-13"]
    assert iso(parse_range("fri to sun", THU)) == ["2026-12-11", "2026-12-12", "2026-12-13"]
    assert iso(parse_range("between 20 dec and 22 dec", SUN)) == ["2026-12-20", "2026-12-21", "2026-12-22"]
    assert len(parse_range("this week", SUN)) == 7
    # single days and stray words are not ranges
    assert parse_range("Saturday", THU) == [] and parse_range("enjoy the sun on saturday", THU) == []
    # past the 16-day forecast horizon is dropped
    assert parse_range("1 jan to 5 jan", SUN) == []


def test_scoring_prefers_the_dry_day():
    dry, wet = score_day({"rain_risk": "low", "temps": [24]}), score_day({"rain_risk": "high", "max_rain_prob": 80})
    assert dry[0] > wet[0] and "Dry" in dry[1] and "80%" in wet[1]
    assert score_day({"rain_risk": "low"}, 2)[0] > dry[0]


def test_a_range_compares_days_then_plans_the_best(settings, world, monkeypatch):
    from datetime import datetime

    from app.orchestrator import agent
    monkeypatch.setattr(agent, "_today", lambda req: (SUN, datetime(2026, 12, 13, 9, 0)))
    world.rain_days = {"2026-12-19"}
    req = PlanRequest(text="Bangalore next weekend, 4 hours, ₹2000, walks and food", day="")
    events = run(req, settings, world)
    days = next(e for e in events if e["type"] == "days")
    assert [d["date"] for d in days["days"]] == ["2026-12-19", "2026-12-20"]
    assert days["picked"] == "2026-12-20" and "Sunday" in days["text"]
    assert final_plan(events)["prefs"]["date"] == days["picked"]
    assert sum(1 for h in world.calls if h == "api.open-meteo.com") == 1


def test_a_pinned_day_skips_the_comparison(settings, world):
    req = PlanRequest(text="Bangalore this weekend, 4 hours, ₹2000", day="2026-12-20")
    events = run(req, settings, world)
    assert not any(e["type"] == "days" for e in events)
