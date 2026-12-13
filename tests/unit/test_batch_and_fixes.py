"""Batched tool inputs, the backup plan's hard rules, and model-only interests offered rather than planned."""

import asyncio
from datetime import date

from app.agents import planner
from app.contracts import Candidate, PlanRequest, Preferences
from app.tools import explore, fx, nudges, planning


def _c(cid, name, cat, kind="activity", indoor=True, crowded=False, cost=200):
    return Candidate(id=cid, name=name, kind=kind, category=cat, cost_pp=cost, duration_min=60,
                     lat=12.97, lon=77.59, indoor=indoor, crowded=crowded)


def _box(cands, monkeypatch=None):
    prefs = Preferences(budget=2000, hours=4, interests=["food", "walks"])
    kit = explore.Kit(http=None, city="Bangalore", lat=12.97, lon=77.59, currency="INR", firecrawl_key="k",
                      searches_left=2)
    return planner.Toolbox(prefs, cands, {}, "Bangalore", kit)


def test_convert_currency_takes_a_batch(monkeypatch):
    monkeypatch.setattr(fx, "_live", {"USD": 1.0, "INR": 90.0, "MYR": 4.5})
    monkeypatch.setitem(fx._state, "at", 10**12)
    box = _box([])
    out = asyncio.run(box.convertCurrency(items=[{"amount": 10, "from": "USD"}, {"amount": 9, "from": "MYR"}]))
    assert "10 USD = 900 INR" in out and "9 MYR = 180 INR" in out


def test_search_web_batch_runs_side_by_side_within_credits(monkeypatch):
    calls = []

    async def fake(kit, q):
        calls.append(q)
        kit.searches_left -= 1
        return {"query": q, "pages": [{"title": "T", "excerpt": "x"}], "names": [q.title()]}

    monkeypatch.setattr(explore, "search_web", fake)
    box = _box([])
    out = asyncio.run(box.searchWeb(queries=["a", "b", "c"]))
    assert calls == ["a", "b"] and "Not run, no search credits left: c" in out
    assert box.kit.found_names == ["A", "B"]


def test_find_nearby_and_summaries_batch(monkeypatch):
    calls = []

    async def near(kit, kinds, radius, veg, known):
        calls.append(list(kinds))
        return {kind: [_c(f"{kind}-1", f"{kind} place", "park")] for kind in kinds}

    async def summ(name, http, timeout=6.0):
        return {"title": name, "summary": f"{name} is nice.", "known_for": []}

    monkeypatch.setattr(explore, "find_nearby_many", near)
    monkeypatch.setattr(explore, "place_summary", summ)
    box = _box([])
    out = asyncio.run(box.findNearby(interests=["lake", "temple"]))
    assert "new lake places" in out and "new temple places" in out and box.added == 2
    assert calls == [["lake", "temple"]]   # one map search for both, not one each
    s = asyncio.run(box.getPlaceSummary(names=["Ulsoor Lake", "ISKCON"]))
    assert "Ulsoor Lake is nice." in s and "ISKCON is nice." in s


def test_validate_plan_checks_several_drafts():
    cands = [_c("a", "Museum", "museum"), _c("b", "Cafe", "cafe", kind="food")]
    box = _box(cands)
    out = box.validatePlan(options=[{"stops": [{"id": "a", "minutes": 60}]}, {"stops": [{"id": "zz"}]}])
    assert out.startswith("Option 1: ") and "\nOption 2: " in out and "fewer than 2 stops" in out


def test_backup_plan_drops_crowded_and_rainy_outdoor_stops():
    prefs = Preferences(budget=3000, hours=4, interests=["walks", "shopping"], avoid_crowds=True, start="14:00")
    cands = [_c("park", "Open Park", "park", indoor=False), _c("mkt", "Busy Market", "market", crowded=True),
             _c("mus", "Museum", "museum"), _c("gal", "Gallery", "gallery"), _c("caf", "Cafe", "cafe", kind="food"),
             _c("caf2", "Tea Room", "cafe", kind="food")]
    weather = {"rainy_hours": list(range(8, 22)), "rain_risk": "high"}
    plan = planning.rule_plan(prefs, cands, weather, "Bangalore")
    ids = {s.candidate_id for s in plan.stops}
    assert ids and not ids & {"park", "mkt"}


def test_model_only_interest_becomes_a_suggestion_not_a_stop():
    from app.tools import preferences as pref_tool
    req = PlanRequest(text="5 day trip to Kuala Lumpur, food and city walks, vegetarian")
    got, _ = pref_tool.merge(req, pref_tool.rule_preferences(req),
                             {"city": "Kuala Lumpur", "interests": ["food", "walks", "shopping"]}, date(2026, 12, 13))
    assert "shopping" not in got.interests and got.inferred == ["shopping"]
    cands = [_c("caf", "Cafe", "cafe", kind="food"), _c("mkt", "Central Market", "market")]
    from app.contracts import Plan, Stop
    plan = Plan(stops=[Stop(candidate_id="caf", start="16:00", end="17:00")], total_cost=300)
    out = nudges.build(plan, got, cands, {c.id: c for c in cands})
    assert any(n["kind"] == "suggest" and "Central Market" in n["text"] for n in out)
