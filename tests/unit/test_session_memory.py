"""Per-session memory in Redis: each conversation keeps its own turns, trip and caches, under its own keys,
with an expiry on every key, and planning still works when Redis is missing or broken."""

import asyncio
from dataclasses import replace

import fakeredis
import httpx
import pytest

from app.contracts.models import PlanRequest
from app.core import store as store_mod
from app.core.llm import LLMClient
from app.core.store import Store, trip_text
from app.orchestrator import agent
from tests.conftest import FakeLLM

URL = "redis://fake:6379/0"
A, B = "sessionAAAA1111", "sessionBBBB2222"


@pytest.fixture()
def fake_redis(monkeypatch):
    server = fakeredis.FakeServer()
    client = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    monkeypatch.setitem(store_mod._CLIENTS, URL, client)
    return client


def _go(coro):
    return asyncio.run(coro)


def test_keys_are_per_session_prefixed_and_expire(fake_redis):
    a, b = Store(URL, A), Store(URL, B)

    async def go():
        await a.set_json("trip", {"city": "Pondicherry"})
        await a.add_turn("user", "3 days in Pondicherry")
        await b.add_turn("user", "Bangalore, 4 hours")
        keys = sorted([k async for k in fake_redis.scan_iter(match="*")])
        ttls = [await fake_redis.ttl(k) for k in keys]
        return keys, ttls, await a.turns(), await b.turns(), await b.get_json("trip"), await a.names()

    keys, ttls, ta, tb, b_trip, a_names = _go(go())
    assert keys == [f"saunter:{A}:trip", f"saunter:{A}:turns", f"saunter:{B}:turns"]
    assert all(0 < t <= store_mod.TTL_SECONDS for t in ttls)          # nothing lives forever
    assert [t["text"] for t in ta] == ["3 days in Pondicherry"]
    assert [t["text"] for t in tb] == ["Bangalore, 4 hours"]          # never another session's turns
    assert b_trip is None and a_names == ["trip", "turns"]


def test_the_window_keeps_only_the_newest_turns(fake_redis):
    s = Store(URL, A)

    async def go():
        for n in range(20):
            await s.add_turn("user" if n % 2 == 0 else "assistant", f"turn {n}")
        return await s.turns()

    rows = _go(go())
    assert len(rows) == store_mod.TURNS_KEPT and rows[-1]["text"] == "turn 19" and rows[0]["text"] == "turn 8"


def test_bad_session_ids_and_missing_redis_turn_memory_off():
    assert not Store(URL, "short").on and not Store(URL, "has space here!").on
    assert not Store("", A).on
    with pytest.raises(ValueError):
        Store(URL, A).key("bad key with spaces")


def test_a_broken_redis_never_breaks_planning(monkeypatch):
    class Broken:
        def __getattr__(self, name):
            raise ConnectionError("down")
    monkeypatch.setitem(store_mod._CLIENTS, URL, Broken())
    s = Store(URL, A)
    assert _go(s.get_json("trip")) is None and _go(s.turns()) == [] and _go(s.set_json("trip", {})) is False


def test_trip_text_lists_every_day():
    text = trip_text({"ask": "3 days", "days_asked": 3, "days": [
        {"label": "Wed 30 Dec", "stops": ["Promenade", "Cafe"]}, {"label": "Thu 31 Dec", "stops": ["Auroville"]}]})
    assert "2 of 3 days" in text and "Day 2 (Thu 31 Dec): Auroville" in text


# ---------- through the whole agent ----------

def _run(req, settings, world, fake=None):
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    llm = LLMClient("https://llm.test/v1", "test-model", "k", transport=httpx.MockTransport(fake.handler)) if fake else None

    async def go():
        return [e async for e in agent.run(req, settings, http, llm)]
    return asyncio.run(go())


def test_a_follow_up_in_the_same_session_remembers_and_reuses(settings, world, fake_redis):
    settings = replace(settings, redis_url=URL)
    first = _run(PlanRequest(text="Bangalore, Saturday, 4 hours, 2000, books and food", session_id=A), settings, world)
    plan = next(e for e in first if e["type"] == "plan")
    calls_before = sum(("overpass" in c or "nominatim" in c) for c in world.calls)
    assert calls_before > 0

    async def peek(sid):
        s = Store(URL, sid)
        return await s.turns(), await s.get_json("trip"), await s.names()
    turns, trip, names = _go(peek(A))
    assert [t["role"] for t in turns] == ["user", "assistant"] and "I planned" in turns[1]["text"]
    assert trip["city"] == "Bangalore" and trip["days"][0]["stops"] == [s["title"] for s in plan["plan"]["stops"]]
    assert any(n.startswith("places:") for n in names)

    # the browser lost its history (a reload), but the session still knows the conversation; the in-process
    # cache is gone too (a new function instance), so only the session's memory can save the map search
    from app.tools import events, places
    places._CACHE.clear()
    events._CACHE.clear()
    second = _run(PlanRequest(text="Bangalore, Saturday, 4 hours, 2000, books and food", session_id=A), settings, world)
    assert any(e["type"] == "plan" for e in second)
    calls_after = sum(("overpass" in c or "nominatim" in c) for c in world.calls)
    assert calls_after == calls_before                       # places came from this session's memory
    assert len(_go(peek(A))[0]) == 4

    # another session starts clean and never sees the first one's trip
    _run(PlanRequest(text="Bangalore, Saturday, 4 hours, 2000, books and food", session_id=B), settings, world)
    b_turns, b_trip, _ = _go(peek(B))
    assert len(b_turns) == 2 and b_trip["ask"].startswith("Bangalore")


def test_the_trip_on_screen_reaches_the_planner_on_a_follow_up(settings, world, fake_redis):
    settings = replace(settings, redis_url=URL)
    _go(Store(URL, A).set_json("trip", {"city": "Bangalore", "ask": "a slow day", "days_asked": 1,
                                         "days": [{"label": "Sat", "stops": ["Cubbon Park", "Green Leaf Cafe"]}]}))
    good = {"title": "Cheaper", "summary": "s", "stops": [
        {"id": "osm-n1", "minutes": 60, "why": "Park."}, {"id": "osm-n3", "minutes": 60, "why": "Cafe."}],
        "tradeoffs": ["a"], "backup": "b"}
    fake = FakeLLM(parse={"intent": "edit", "edit": "make it cheaper", "city": "Bangalore", "budget": 2000, "hours": 4},
                   replies=[good])
    prev = {"stop_ids": ["osm-n1", "osm-n3"], "stop_names": ["Cubbon Park", "Green Leaf Cafe"],
            "prefs": {"city": "Bangalore", "budget": 2000, "hours": 4, "currency": "INR"}}
    _run(PlanRequest(text="make it cheaper", session_id=A, previous=prev), settings, world, fake)
    planner_asks = [m for m in fake.seen if "The trip on screen" in m]
    assert planner_asks, "the planner should see the saved trip on a follow-up"


def test_long_stays_ask_what_they_enjoy_once(settings, world):
    events = _run(PlanRequest(text="3 days in Pondicherry for new year, no budget"), settings, world)
    ask = next(e for e in events if e["type"] == "clarify")
    assert [q["id"] for q in ask["questions"]] == ["interests"] and "You decide" in ask["questions"][0]["options"]
    again = _run(PlanRequest(text="3 days in Pondicherry for new year, no budget",
                             answers={"interests": "Beaches"}), settings, world)
    assert not any(e["type"] == "clarify" for e in again)


def test_a_stay_sends_back_the_whole_trip_budget_not_one_days_share(settings, world):
    events = _run(PlanRequest(text="3 days in Bangalore, 9000 budget, we like food, walks and books"), settings, world)
    plan = next(e for e in events if e["type"] == "plan")
    assert plan["budget"] == 9000 and plan["prefs"]["budget"] == 9000   # a follow-up starts from the trip's total


def test_each_layer_gets_its_own_effort_and_reasoning_room():
    llm = LLMClient("https://llm.test/v1", "m", "k", efforts={"planner": "medium", "writer": "high"},
                    reasoning_tokens={"planner": 1500, "writer": 800})
    assert llm.effort_for("plan_2") == "medium" and llm.effort_for("route") == "low"
    assert llm.tokens_for("plan", 1800) == 3300 and llm.tokens_for("route", 450) == 450


def test_after_a_reload_a_follow_up_still_changes_the_same_trip(settings, world, fake_redis):
    settings = replace(settings, redis_url=URL)
    _run(PlanRequest(text="3 days in Bangalore, 9000 budget, we like food, walks and books", session_id=A), settings, world)
    trip = _go(Store(URL, A).get_json("trip"))
    assert trip["previous"]["stop_ids"] and trip["previous"]["prefs"]["budget"] == 9000
    # the browser sends no history and no plan, as after a reload: the session supplies both
    events = _run(PlanRequest(text="make it cheaper", session_id=A), settings, world)
    plan = next(e for e in events if e["type"] == "plan")
    assert plan["days"] == 3 and plan["prefs"]["city"] == "Bangalore"
