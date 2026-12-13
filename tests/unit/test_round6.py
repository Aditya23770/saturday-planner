"""Round 6: swap a stop instantly, "not for me", check a saved plan again, trimmed text."""

from datetime import date

import httpx
import pytest
from fastapi.testclient import TestClient

from app.contracts import Candidate, PlanRequest, Preferences, RecheckRequest
from app.tools import planning, recheck
from tests.unit.test_agent import BRIEF, final_plan, run


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_PER_MINUTE", "1000")
    monkeypatch.setenv("RATE_LIMIT_PER_DAY", "1000")
    monkeypatch.delenv("KV_REST_API_URL", raising=False)
    monkeypatch.delenv("UPSTASH_REDIS_REST_URL", raising=False)
    from app import main
    from app.core import ratelimit
    ratelimit.reset()
    return TestClient(main.app)


def test_every_stop_offers_swaps_that_fit(settings, world):
    e = final_plan(run(BRIEF, settings, world))
    for option in e["options"]:
        planned = {s["candidate_id"] for s in option["stops"]}
        spare = e["budget"] - option["total_cost"]
        for s in option["stops"]:
            assert s["place"]["id"] == s["candidate_id"]
            assert len(s["alternatives"]) <= 3
            for alt in s["alternatives"]:
                assert alt["id"] not in planned
                assert (alt["kind"] == "food") == (s["kind"] == "food")
                assert alt["cost_pp"] <= s["cost"] + spare
    assert any(s["alternatives"] for s in e["plan"]["stops"])


def test_swap_retimes_without_the_model(settings, world, client):
    e = final_plan(run(BRIEF, settings, world))
    plan, prefs = e["plan"], e["prefs"]
    k = next(i for i, s in enumerate(plan["stops"]) if s["alternatives"])
    stops = []
    for i, s in enumerate(plan["stops"]):
        minutes = (int(s["end"][:2]) * 60 + int(s["end"][3:])) - (int(s["start"][:2]) * 60 + int(s["start"][3:]))
        place = s["alternatives"][0] if i == k else s["place"]
        alts = [a for a in s["alternatives"] if a["id"] != place["id"]] + ([s["place"]] if i == k else [])
        stops.append({"place": place, "minutes": minutes, "why": s["why"], "alternatives": alts})
    r = client.post("/api/reschedule", json={"prefs": prefs, "city": "Bangalore", "stops": stops})
    assert r.status_code == 200
    new = r.json()["plan"]
    assert new["stops"][k]["candidate_id"] == plan["stops"][k]["alternatives"][0]["id"]
    assert [s["candidate_id"] for i, s in enumerate(new["stops"]) if i != k] == \
           [s["candidate_id"] for i, s in enumerate(plan["stops"]) if i != k]
    assert plan["stops"][k]["candidate_id"] in {a["id"] for a in new["stops"][k]["alternatives"]}
    assert new["stops"][0]["start"] == plan["stops"][0]["start"]
    for a, b in zip(new["stops"], new["stops"][1:]):
        assert a["end"] <= b["start"]


def test_swap_rejects_what_the_server_never_made(client):
    bad = {"prefs": {}, "city": "Bangalore", "stops": [{"place": {"id": "x"}, "minutes": 60}]}
    assert client.post("/api/reschedule", json=bad).status_code == 422
    ok_place = {"id": "a", "name": "A", "kind": "activity", "category": "park"}
    assert client.post("/api/reschedule", json={"prefs": {}, "city": "B", "stops": []}).status_code == 422
    r = client.post("/api/reschedule", json={"prefs": {"budget": "lots"}, "city": "B",
                                             "stops": [{"place": ok_place, "minutes": 60}]})
    assert r.status_code == 422


def test_swap_over_budget_is_flagged():
    prefs = Preferences(city="Bangalore", budget=500, hours=3, start_time="16:00")
    pricey = Candidate(id="p", name="Pricey", kind="activity", category="museum", cost_pp=900)
    cheap = Candidate(id="c", name="Cheap", kind="food", category="cafe", cost_pp=100)
    plan = planning.reschedule(prefs, [(pricey, 60, ""), (cheap, 60, "")], "Bangalore")
    assert any(i.code == "over_budget" for i in plan.issues)


def test_not_for_me_keeps_a_place_out(settings, world):
    first = final_plan(run(BRIEF, settings, world))["plan"]
    gone = first["stops"][0]["title"]
    req = BRIEF.model_copy(update={"avoid": [gone.upper() + "  "]})
    again = final_plan(run(req, settings, world))
    for option in again["options"]:
        names = [s["title"] for s in option["stops"]] + [a["name"] for s in option["stops"] for a in s["alternatives"]]
        assert gone not in names


def test_avoid_list_is_bounded():
    with pytest.raises(ValueError):
        PlanRequest(text="x", avoid=["a"] * 31)


def _recheck(world, stops, day):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(world.handler)) as http:
            return await recheck.recheck(RecheckRequest.model_validate(
                {"city": "Bangalore", "date": day.isoformat(), "stops": stops}), http, date(2026, 12, 13))
    import asyncio
    return asyncio.run(go())


def test_check_again_flags_rain_and_closed_places(world):
    park = {"id": "p", "name": "Cubbon Park", "kind": "activity", "category": "park", "indoor": False}
    museum = {"id": "m", "name": "Museum", "kind": "activity", "category": "museum", "indoor": True,
              "hours": "Tu-Su 10:00-17:00"}
    world.rain_hours = (16, 17)
    out = _recheck(world, [{"place": park, "start": "16:00", "end": "17:00"},
                           {"place": museum, "start": "17:30", "end": "18:30"}], date(2026, 12, 19))
    assert not out["ok"]
    assert any("Rain" in n and "Cubbon Park" in n for n in out["notes"])
    assert any("Museum" in n for n in out["notes"])


def test_check_again_all_good_and_past_days(world):
    cafe = {"id": "c", "name": "Cafe", "kind": "food", "category": "cafe", "indoor": True}
    assert _recheck(world, [{"place": cafe, "start": "12:00", "end": "13:00"}], date(2026, 12, 19))["ok"]
    past = _recheck(world, [{"place": cafe, "start": "12:00", "end": "13:00"}], date(2026, 12, 1))
    assert not past["ok"] and "passed" in past["weather"]


def test_recheck_endpoint_validates(client):
    assert client.post("/api/recheck", json={"city": "B", "date": "soon", "stops": []}).status_code == 422


def test_long_prose_is_trimmed_not_retried(settings, world):
    from tests.conftest import FakeLLM
    from tests.unit.test_contracts import GOOD
    long = {"options": [{**GOOD["options"][0], "summary": "word " * 300, "tradeoffs": ["very " * 100]}]}
    fake = FakeLLM(parse={"energy": "low"}, replies=[long])
    events = run(BRIEF, settings, world, fake)
    assert final_plan(events)["plan"]["composed_by"] == "model"
    assert events[-1]["stats"]["llm_calls"] == 3
