import asyncio

import httpx

from app.contracts import PlanRequest
from app.core.llm import LLMClient
from app.orchestrator import agent
from tests.conftest import FakeLLM

BRIEF = PlanRequest(city="Bangalore", budget=2000, available_time="4 hours",
                    mood="tired but wants to do something fun", interests=["food", "music", "walks"],
                    constraints=["vegetarian", "avoid crowded places"])


def run(req, settings, world, fake=None):
    http = httpx.AsyncClient(transport=httpx.MockTransport(world.handler))
    llm = LLMClient("https://llm.test/v1", "test-model", "k", transport=httpx.MockTransport(fake.handler)) if fake else None

    async def go():
        return [e async for e in agent.run(req, settings, http, llm)]
    return asyncio.run(go())


def final_plan(events):
    return next(e for e in events if e["type"] == "plan")


def test_brief_example_with_model(settings, world):
    good = {"title": "Slow evening", "summary": "s", "stops": [
        {"id": "osm-n1", "minutes": 50, "why": "A shaded walk."},
        {"id": "osm-n3", "minutes": 60, "why": "Veg cafe."},
        {"id": "osm-w5", "minutes": 90, "why": "Live music."}], "tradeoffs": ["a", "b"], "backup": "Go to the bookshop."}
    fake = FakeLLM(parse={"energy": "low", "search_queries": []}, replies=[good])
    events = run(BRIEF, settings, world, fake)
    plan = final_plan(events)["plan"]
    assert plan["composed_by"] == "model"
    assert [s["candidate_id"] for s in plan["stops"]] == ["osm-n1", "osm-n3", "osm-w5"]
    assert plan["total_cost"] <= 2000
    assert plan["total_minutes"] <= 240
    assert not [i for i in plan["issues"] if i["severity"] == "error"]
    assert events[-1]["type"] == "done" and events[-1]["stats"]["llm_calls"] == 3   # extractor, planner, writer
    # the trace names at least three tools
    tools = {e["tool"] for e in events if e["type"] == "step" and e["tool"]}
    assert len(tools) >= 4


def test_checker_sends_problems_back_and_model_fixes(settings, world):
    bad = {"title": "t", "stops": [{"id": "osm-n6", "minutes": 60, "why": "mall"},
                                   {"id": "osm-n4", "minutes": 60, "why": "meat"}]}
    good = {"title": "t", "stops": [{"id": "osm-n1", "minutes": 60, "why": "walk"},
                                    {"id": "osm-n7", "minutes": 60, "why": "veg"},
                                    {"id": "osm-w5", "minutes": 80, "why": "music"}]}
    fake = FakeLLM(replies=[bad, good])
    events = run(BRIEF, settings, world, fake)
    plan = final_plan(events)["plan"]
    assert [s["candidate_id"] for s in plan["stops"]] == ["osm-n1", "osm-n7", "osm-w5"]
    assert any(e["type"] == "step" and e["id"] == "check0" and e["status"] == "failed" for e in events)
    # the crowded mall and the meat place are never offered on a vegetarian, crowd-free day, so a pick of them
    # is sent back as a place the tools did not find, and the model fixes it
    assert "no stops from the list" in fake.planner_seen[-1]
    first_context = fake.planner_seen[0]
    assert "osm-n6" not in first_context and "osm-n4" not in first_context


def test_model_down_falls_back_to_rules(settings, world):
    events = run(BRIEF, settings, world, FakeLLM(fail=True))
    plan = final_plan(events)["plan"]
    assert plan["composed_by"] == "rules"
    assert len(plan["stops"]) >= 2
    ids = [s["candidate_id"] for s in plan["stops"]]
    assert "osm-n4" not in ids and "osm-n6" not in ids  # not veg, crowded mall
    assert plan["total_cost"] <= 2000 and plan["total_minutes"] <= 240


def test_no_model_configured_still_plans(settings, world):
    events = run(BRIEF, settings, world, None)
    assert final_plan(events)["plan"]["composed_by"] == "rules"


def test_overpass_down_uses_curated_list(settings, world):
    world.overpass_ok = False
    events = run(BRIEF, settings, world, None)
    plan = final_plan(events)["plan"]
    assert all(s["source"] in ("curated list", "Firecrawl") for s in plan["stops"])
    assert not any(s["candidate_id"] in ("cur-mtr", "cur-vb", "cur-rameshwaram") for s in plan["stops"])
    assert any("hand-picked" in t for t in plan["tradeoffs"])


def test_everything_down_still_answers(settings, world):
    world.overpass_ok = world.weather_ok = world.search_ok = False
    req = BRIEF.model_copy(update={"city": "Nagpur"})
    events = run(req, settings, world, None)
    plan = final_plan(events)["plan"]
    assert len(plan["stops"]) >= 2
    assert "no forecast" in plan["weather_note"].lower()


def test_rain_keeps_outdoor_stops_out(settings, world):
    world.rain_hours = tuple(range(14, 22))
    events = run(BRIEF, settings, world, None)
    plan = final_plan(events)["plan"]
    assert not any(s["category"] in ("park", "garden", "lake") for s in plan["stops"])


def test_missing_city_asks_a_question(settings, world):
    events = run(PlanRequest(text="I have 3 hours and 1000 rupees, want food"), settings, world, None)
    clarify = next(e for e in events if e["type"] == "clarify")
    assert clarify["questions"][0]["id"] == "city"
    assert not any(e["type"] == "plan" for e in events)


def test_answer_to_question_resumes(settings, world):
    req = PlanRequest(text="I have 3 hours and 1000 rupees, want food", answers={"city": "Bangalore"})
    events = run(req, settings, world, None)
    assert final_plan(events)["plan"]["total_cost"] <= 1000


def test_tiny_budget_reports_honestly(settings, world):
    req = BRIEF.model_copy(update={"budget": 50})
    plan = final_plan(run(req, settings, world, None))["plan"]
    assert plan["total_cost"] <= 50 or any(i["code"] == "over_budget" for i in plan["issues"])


def test_event_leads_are_streamed(settings, world):
    events = run(BRIEF, settings, world, None)
    leads = next(e for e in events if e["type"] == "leads")
    assert leads["events"][0]["url"].startswith("https://allevents.in")
