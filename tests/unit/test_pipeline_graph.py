"""One test per branch of the agent pipeline (docs/pipeline-graph.md), all offline: the map, weather, events and
the model are played by fakes, so no credits are spent.

extractor (parseUserPreferences) -> context -> planner (ReAct: tools, final, checker) -> writer (streamed)
"""

import asyncio
import json

import httpx

from app.agents import planner, writer
from app.contracts import PlanRequest
from app.core.llm import LLMClient
from tests.conftest import FakeLLM
from tests.unit.test_agent import BRIEF, final_plan, run

# the brief's own example, exactly as the Notion page gives it
BRIEF_JSON = {"city": "Bangalore", "budget": 2000, "available_time": "4 hours",
              "mood": "tired but wants to do something fun", "interests": ["food", "music", "walks"],
              "constraints": ["vegetarian", "avoid crowded places"]}
GOOD = {"title": "Slow evening", "summary": "s", "stops": [
    {"id": "osm-n1", "minutes": 50, "why": "A shaded walk."},
    {"id": "osm-n3", "minutes": 60, "why": "Veg cafe."},
    {"id": "osm-w5", "minutes": 90, "why": "Live music."}], "tradeoffs": ["a", "b"], "backup": "Go to the bookshop."}
STOPS = json.dumps({"stops": [{"id": "osm-n1", "minutes": 50}, {"id": "osm-n3", "minutes": 60}]})


def steps(events, tool=None):
    return [e for e in events if e["type"] == "step" and (tool is None or e["tool"] == tool)]


# ---------- the brief's example, end to end ----------

def test_brief_json_runs_every_named_tool(settings, world):
    """The exact input from the brief goes through all six tools it names, and the plan respects it."""
    fake = FakeLLM(parse={"energy": "low"}, replies=[
        '<thought>Food first.</thought><tool name="getFoodOptions">{"max_price": 600}</tool>',
        f'<tool name="estimateCost">{STOPS}</tool>',
        f"<final>{json.dumps(GOOD)}</final>"])
    events = run(PlanRequest.model_validate(BRIEF_JSON), settings, world, fake)
    tools = {e["tool"] for e in steps(events)}
    for name in ("parseUserPreferences", "getActivityOptions", "getFoodOptions", "estimateCost", "validatePlan",
                 "generateFinalPlan"):
        assert name in tools, f"{name} missing from the trace: {sorted(tools)}"
    plan = final_plan(events)["plan"]
    assert plan["composed_by"] == "model" and plan["total_cost"] <= 2000 and plan["total_minutes"] <= 240
    assert not [i for i in plan["issues"] if i["severity"] == "error"]
    story = next(e for e in events if e["type"] == "story")
    assert story["summary"] and set(story["why"]) == {"osm-n1", "osm-n3", "osm-w5"}
    # the tool results went back to the planner as observations
    assert "<observation tool=\"getFoodOptions\">" in fake.planner_seen[1]
    assert "Total cost" in fake.planner_seen[2] and "fits" in fake.planner_seen[2]


# ---------- planner branches ----------

def test_planner_food_tool_respects_the_diet(settings, world):
    fake = FakeLLM(parse={"energy": "low"}, replies=['<tool name="getFoodOptions">{}</tool>', GOOD])
    run(BRIEF, settings, world, fake)
    seen = fake.planner_seen[1]
    assert "Green Leaf" in seen and "Meat Palace" not in seen


def test_repeated_tool_call_is_stopped_and_the_planner_is_told_to_finish(settings, world):
    call = '<tool name="getActivityOptions">{"interest": "music"}</tool>'
    fake = FakeLLM(parse={"energy": "low"}, replies=[call, call, GOOD])
    events = run(BRIEF, settings, world, fake)
    assert "already have that result" in fake.planner_seen[2]
    assert len(steps(events, "getActivityOptions")) == 2 + 2   # the gather step (running, done) + one tool call
    assert final_plan(events)["plan"]["composed_by"] == "model"


def test_a_planner_that_never_finishes_falls_back_to_rules(settings, world):
    calls = [f'<tool name="getActivityOptions">{{"interest": "x{i}"}}</tool>' for i in range(8)]
    fake = FakeLLM(parse={"energy": "low"}, replies=calls)
    events = run(BRIEF, settings, world, fake)
    plan = final_plan(events)["plan"]
    assert plan["composed_by"] == "rules" and plan["total_cost"] <= 2000
    assert any(e["status"] == "fallback" and e["id"] == "draft" for e in steps(events))
    assert not [e for e in events if e["type"] == "story"]   # rules plans keep their own words


def test_unknown_tool_gets_the_list_of_real_tools(settings, world):
    fake = FakeLLM(parse={"energy": "low"}, replies=['<tool name="bookTable">{}</tool>', GOOD])
    events = run(BRIEF, settings, world, fake)
    assert "There is no tool called bookTable" in fake.planner_seen[1] and "getFoodOptions" in fake.planner_seen[1]
    assert final_plan(events)["plan"]["composed_by"] == "model"


def test_two_empty_replies_fall_back_to_rules(settings, world):
    fake = FakeLLM(parse={"energy": "low"}, replies=["", ""])
    events = run(BRIEF, settings, world, fake)
    assert final_plan(events)["plan"]["composed_by"] == "rules"
    assert any("went quiet" in e["detail"] for e in steps(events))


def test_one_empty_reply_is_retried(settings, world):
    fake = FakeLLM(parse={"energy": "low"}, replies=["", GOOD])
    assert final_plan(run(BRIEF, settings, world, fake))["plan"]["composed_by"] == "model"


def test_invented_place_is_sent_back_and_fixed(settings, world):
    bad = {"stops": [{"id": "osm-n1", "minutes": 50}, {"id": "made-up", "minutes": 60}]}
    fake = FakeLLM(parse={"energy": "low"}, replies=[bad, GOOD])
    events = run(BRIEF, settings, world, fake)
    assert "'made-up' is not one of the listed places" in fake.planner_seen[1]
    assert [s["candidate_id"] for s in final_plan(events)["plan"]["stops"]] == ["osm-n1", "osm-n3", "osm-w5"]


def test_validate_plan_tool_reports_broken_rules(settings, world):
    meat = json.dumps({"stops": [{"id": "osm-n4", "minutes": 60}, {"id": "osm-n6", "minutes": 60}]})
    fake = FakeLLM(parse={"energy": "low"}, replies=[f'<tool name="validatePlan">{meat}</tool>', GOOD])
    run(BRIEF, settings, world, fake)
    # on a vegetarian, crowd-free day the meat place and the crowded mall are not offered at all,
    # so a draft that names them is sent back for ids from the list
    assert "ids from the context" in fake.planner_seen[1]
    assert "osm-n4" not in fake.planner_seen[0] and "osm-n6" not in fake.planner_seen[0]


def test_model_down_falls_back_to_rules_with_a_plain_trace(settings, world):
    fake = FakeLLM(fail=True)
    events = run(BRIEF, settings, world, fake)
    plan = final_plan(events)["plan"]
    assert plan["composed_by"] == "rules" and plan["stops"]
    assert events[-1]["type"] == "done"


def test_parse_turn_is_lenient():
    assert planner.parse_turn('<tool name=estimateCost>{"stops": []}').kind == "tool"
    assert planner.parse_turn("Here you go: " + json.dumps(GOOD)).kind == "final"
    assert planner.parse_turn("<final>not json</final>").data is None
    assert planner.parse_turn("   ").kind == "empty"
    t = planner.parse_turn('<thought>cheap first</thought>\n<tool name="getFoodOptions">{"max_price": "300"}</tool>')
    assert t.name == "getFoodOptions" and t.args == {"max_price": "300"} and t.thought == "cheap first"


# ---------- writer branches ----------

def test_writer_streams_words_then_the_final_story(settings, world):
    fake = FakeLLM(parse={"energy": "low"}, replies=[GOOD])
    events = run(BRIEF, settings, world, fake)
    writes = [e for e in events if e["type"] == "write"]
    assert len(writes) > 5   # it arrived in pieces
    summary = "".join(e["delta"] for e in writes if e["field"] == "summary")
    assert summary == "A slow, easy day that suits how you feel."
    assert {e["id"] for e in writes if e["field"] == "why"} == {"osm-n1", "osm-n3", "osm-w5"}
    order = [e["type"] for e in events]
    assert order.index("plan") < order.index("write") < order.index("story") < order.index("done")
    assert fake.bodies[-1].get("stream") is True


def test_writer_down_keeps_the_planners_words(settings, world):
    fake = FakeLLM(parse={"energy": "low"}, replies=[GOOD], writer=False)
    events = run(BRIEF, settings, world, fake)
    plan = final_plan(events)["plan"]
    assert plan["stops"][0]["why"] == "A shaded walk."
    assert not [e for e in events if e["type"] == "story"]
    assert any(e["id"] == "write" and e["status"] == "fallback" for e in steps(events))


def test_writer_without_streaming_still_writes(settings, world):
    fake = FakeLLM(parse={"energy": "low"}, replies=[GOOD], stream=False)
    events = run(BRIEF, settings, world, fake)
    story = next(e for e in events if e["type"] == "story")
    assert story["summary"].startswith("A slow")


def test_writer_text_with_no_tags_is_not_used(settings, world):
    fake = FakeLLM(parse={"energy": "low"}, replies=[GOOD], writer="Sure! Here is a lovely day for you.")
    events = run(BRIEF, settings, world, fake)
    assert not [e for e in events if e["type"] == "story"]
    assert final_plan(events)["plan"]["summary"] == "s"


def test_writer_reason_for_a_stop_not_in_the_plan_is_dropped(settings, world):
    text = '<summary>Nice.</summary><why id="osm-n1">Fits.</why><why id="osm-n99">Ghost.</why>'
    fake = FakeLLM(parse={"energy": "low"}, replies=[GOOD], writer=text)
    story = next(e for e in run(BRIEF, settings, world, fake) if e["type"] == "story")
    assert story["why"]["osm-n1"] == "Fits."
    assert "osm-n99" not in story["why"]


def test_writer_is_skipped_when_time_is_short(settings, world):
    from dataclasses import replace
    fake = FakeLLM(parse={"energy": "low"}, replies=[GOOD])
    events = run(BRIEF, replace(settings, total_seconds=0.001, writer_seconds=12, planner_seconds=5), world, fake)
    assert not [e for e in events if e["type"] in ("write", "story")]


def test_tag_stream_handles_tags_split_across_pieces():
    ts = writer.TagStream()
    text = '<summary>Calm day.</summary>\n<why id="a">Quiet park.</why><tradeoffs>One.\nTwo.</tradeoffs><backup>Cafe.</backup>'
    out = []
    for i in range(0, len(text), 3):
        out += list(ts.feed(text[i:i + 3]))
    out += list(ts.flush())
    joined = {}
    for field, sid, delta in out:
        joined[(field, sid)] = joined.get((field, sid), "") + delta
    assert joined[("summary", "")] == "Calm day."
    assert joined[("why", "a")] == "Quiet park."
    assert joined[("backup", "")] == "Cafe."
    assert "<" not in "".join(joined.values())


def test_stream_text_drops_thinking():
    sse = "".join(f"data: {json.dumps({'choices': [{'delta': {'content': c}}]})}\n\n"
                  for c in ["<think>hmm", " ok</think>Hel", "lo"]) + "data: [DONE]\n\n"
    llm = LLMClient("https://llm.test/v1", "m", "k", transport=httpx.MockTransport(
        lambda r: httpx.Response(200, headers={"content-type": "text/event-stream"}, content=sse.encode())))

    async def go():
        return "".join([p async for p in llm.stream_text([{"role": "user", "content": "x"}])])
    assert asyncio.run(go()) == "Hello"


# ---------- extractor branches (parseUserPreferences), from the QA pass ----------

def _rules_run(settings, world, **kw):
    from dataclasses import replace
    return run(PlanRequest(**kw), replace(settings, llm_model="", llm_api_key=""), world)


def _prefs(events):
    e = next((e for e in events if e["type"] == "plan"), None)
    return e["prefs"] if e else next(e for e in events if e["type"] == "prefs")["prefs"]


def test_time_windows_and_end_times_are_read():
    from app.tools.preferences import parse_until, parse_window
    assert parse_window("free 6 am to 9 am") == ("06:00", "09:00")
    assert parse_window("6-9 pm") == ("18:00", "21:00")
    assert parse_window("10 to 4pm") == ("10:00", "16:00")
    assert parse_window("14:00 till 18:30") == ("14:00", "18:30")
    assert parse_window("I have 4 hours") is None
    assert parse_until("free till 6pm") == "18:00" and parse_until("back by 5") == "17:00"


def test_a_lone_number_is_the_budget_but_dates_and_distances_are_not():
    from app.tools.preferences import bare_budget
    assert bare_budget("Bangalore 3000 food walks") == 3000
    assert bare_budget("4 hours on 20 dec 2026") is None
    assert bare_budget("Pune 5 km walk") is None


def test_the_message_budget_beats_the_form_and_says_so(settings, world):
    prefs = _prefs(_rules_run(settings, world, text="Bangalore saturday ₹3000", budget=8000, available_time="4 hours"))
    assert prefs["budget"] == 3000
    assert any("your message" in a for a in prefs["assumptions"])


def test_a_window_sets_start_and_hours(settings, world):
    prefs = _prefs(_rules_run(settings, world, text="Bangalore saturday 3000 from 6 am to 9 am"))
    assert prefs["start_time"] == "06:00" and prefs["hours"] == 3


def test_free_until_works_back_the_start(settings, world):
    prefs = _prefs(_rules_run(settings, world, text="Bangalore saturday 3000 food", available_time="4 hours",
                              answers={"hours": "till 6pm"}))
    assert prefs["start_time"] == "14:00"


def test_a_city_sunrise_starts_before_first_light(settings, world):
    prefs = _prefs(_rules_run(settings, world, text="Sunrise in Bangalore this Saturday, 2000, 4 hours"))
    assert prefs["start_time"] < "07:00"
    assert any("Sunrise is at" in a for a in prefs["assumptions"])


def test_two_days_in_a_city_is_a_stay_not_a_weekend_away():
    from app.tools.preferences import parse_trip
    assert parse_trip("2 days in Paris") == ""
    assert parse_trip("2 days away from Bangalore") == "weekend"


def test_rupees_use_indian_grouping():
    from app.tools.preferences import fmt_money
    assert fmt_money(150000, "INR") == "₹1,50,000"
