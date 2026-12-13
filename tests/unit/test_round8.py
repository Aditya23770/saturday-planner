"""Round 8: stronger entity extraction, a context report the planner reads first, tools that rebuild the
context (findNearby, searchWeb, addPlaces, getPlaceSummary), write-ups never left cut off, one model per layer."""

import asyncio
from datetime import date

import httpx

from app.agents import planner as planner_agent
from app.agents import writer as writer_agent
from app.contracts import Candidate, Plan, PlanRequest, Preferences, RouterOut
from app.core.config import load_settings
from app.core.llm import LLMClient
from app.orchestrator import report
from app.tools import explore
from app.tools.planning import MIN_MINUTES, picks_from_model
from app.tools.preferences import find_interests, find_musts, find_sun_event, merge, parse_range, rule_preferences
from tests.conftest import FakeLLM
from tests.unit.test_agent import final_plan, run

SUNDAY = date(2026, 12, 13)


# ---------- entities ----------

def test_interest_aliases_map_to_the_canonical_list():
    out = RouterOut.model_validate({"intent": "plan", "interests": ["temples", "ghat", "cinema", "pub", "sunset", "yoga"]})
    assert out.interests == ["spiritual", "movies", "nightlife", "views", "wellness"]


def test_movie_theatre_is_movies_not_a_stage_play():
    assert "movies" in find_interests("a movie theatre with my friends")
    assert "theatre" not in find_interests("a movie theatre with my friends")
    assert "theatre" in find_interests("a stage play at the theatre")


def test_must_haves_and_sun_event():
    musts = find_musts("temples and ghats in varanasi, catch the aarti")
    assert {"a temple", "the ghats", "an aarti"} <= set(musts)
    assert find_sun_event("catch the sunrise and be back by noon") == "sunrise"
    assert find_sun_event("golden hour by the sea") == "sunset"


def test_next_saturday_and_sunday_are_next_weeks_days():
    days = parse_range("next saturday and sunday", SUNDAY)
    assert [d.isoformat() for d in days] == ["2026-12-19", "2026-12-20"]


def test_two_day_trip_plans_both_days_instead_of_comparing():
    req = PlanRequest(text="A 2 day trip to Jaipur next Saturday and Sunday")
    prefs, _ = merge(req, rule_preferences(req), {"city": "Jaipur", "day": "2026-12-19", "day_end": "2026-12-20"}, SUNDAY)
    assert prefs.date == "2026-12-19" and prefs.range == []


def test_back_by_noon_keeps_the_end_and_leaves_the_start_free():
    req = PlanRequest(text="Pune sunrise trek, ₹1500, back by noon")
    prefs, _ = merge(req, rule_preferences(req), {"city": "Pune", "sun_event": "sunrise"}, SUNDAY)
    assert prefs.sun_event == "sunrise" and prefs.end_by == "12:00" and not prefs.start_given


def test_a_film_is_never_squeezed_under_its_length():
    c = Candidate(id="c1", name="PVR", kind="activity", category="cinema", duration_min=150)
    picks, _ = picks_from_model({"stops": [{"id": "c1", "minutes": 60}]}, {"c1": c})
    assert picks[0][1] >= MIN_MINUTES["cinema"]


# ---------- the context report ----------

def _prefs(**kw) -> Preferences:
    base = {"city": "Varanasi", "date": "2026-12-19", "day_label": "Saturday", "interests": ["spiritual", "food"],
            "must_include": ["a temple", "the ghats"]}
    base.update(kw)
    return Preferences(**base)


def test_report_lists_what_is_missing():
    cands = [Candidate(id="f1", name="Cafe", kind="food", category="cafe")]
    text = report.build(_prefs(), [("getActivityOptions", "1 place")], cands, "About Varanasi: holy city.")
    assert "must-have \"a temple\"" in text and "must-have \"the ghats\"" in text
    assert "getPlaceSummary: About Varanasi" in text


def test_report_says_nothing_is_missing_when_covered():
    cands = [Candidate(id="t1", name="Temple", kind="activity", category="worship"),
             Candidate(id="g1", name="Assi Ghat", kind="activity", category="ghat")]
    assert report.gaps(_prefs(), cands) == []


# ---------- the exploring tools ----------

def _kit(handler, key="fc-test", searches=1):
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return explore.Kit(http=http, city="Varanasi", lat=25.31, lon=83.01, currency="INR", firecrawl_key=key,
                       searches_left=searches, adds_left=2, timeout=2)


def test_place_names_come_from_numbered_lists_and_headings():
    md = "# Top 10 temples in Varanasi\n1. Kashi Vishwanath Temple: the main one\n## Sankat Mochan Temple\n- **Durga Temple** - red"
    assert explore.place_names(md) == ["Kashi Vishwanath Temple", "Sankat Mochan Temple", "Durga Temple"]


def test_one_web_search_per_plan_and_names_found():
    calls = []

    def handler(req):
        calls.append(req.url.host)
        return httpx.Response(200, json={"data": {"web": [{"title": "Temples", "url": "https://x.test/t",
                                                           "markdown": "1. Kashi Vishwanath Temple: main"}]}})
    kit = _kit(handler)
    first = asyncio.run(explore.search_web(kit, "top temples worth visiting"))
    second = asyncio.run(explore.search_web(kit, "another search"))
    assert first["names"] == ["Kashi Vishwanath Temple"] and "Varanasi" in first["query"]
    assert "error" in second and calls.count("api.firecrawl.dev") == 1


def test_add_places_puts_names_on_the_map_and_skips_far_ones(monkeypatch):
    real_sleep = asyncio.sleep
    monkeypatch.setattr(explore.asyncio, "sleep", lambda *_: real_sleep(0))

    def handler(req):
        q = req.url.params.get("q", "")
        if q.startswith("Far"):
            return httpx.Response(200, json=[{"lat": "28.6", "lon": "77.2"}])
        return httpx.Response(200, json=[{"lat": "25.311", "lon": "83.010"}])
    out = asyncio.run(explore.add_places(_kit(handler), ["Kashi Vishwanath Temple", "Far Temple"], "spiritual", set()))
    assert [c.name for c in out] == ["Kashi Vishwanath Temple"] and out[0].category == "worship"
    assert out[0].id.startswith("web-")


def test_place_summary_reads_wikipedia_and_finds_what_it_is_known_for():
    def handler(req):
        if "w/api.php" in str(req.url):
            return httpx.Response(200, json={"query": {"search": [{"title": "Varanasi"}]}})
        return httpx.Response(200, json={"extract": "Varanasi is a holy city on the Ganges, known for its ghats and temples."})
    info = asyncio.run(explore.place_summary("Varanasi", _kit(handler).http))
    assert info["title"] == "Varanasi" and info["known_for"][0] == "spiritual"


def test_planner_tool_adds_places_the_plan_can_use(monkeypatch):
    found = [Candidate(id="osm-t9", name="Sankat Mochan", kind="activity", category="worship")]

    async def fake_nearby(kit, kinds, radius, veg, known):
        return {k: found for k in kinds}
    monkeypatch.setattr(explore, "find_nearby_many", fake_nearby)
    cands = [Candidate(id="f1", name="Cafe", kind="food", category="cafe")]
    box = planner_agent.Toolbox(_prefs(), cands, {}, "Varanasi", _kit(lambda r: httpx.Response(404)))
    out = asyncio.run(box.call("findNearby", {"interest": "spiritual"}))
    assert "osm-t9" in out and "osm-t9" in box.by_id and cands[-1].id == "osm-t9"


def test_exploring_tools_are_off_without_a_kit():
    box = planner_agent.Toolbox(_prefs(), [], {}, "Varanasi", None)
    assert "There is no tool called searchWeb" in asyncio.run(box.call("searchWeb", {"query": "x"}))


def test_planner_reads_the_context_report_first(settings, world):
    fake = FakeLLM(parse={"city": "Bangalore", "interests": ["music"]},
                   replies=[{"stops": [{"id": "osm-n1", "minutes": 60}, {"id": "osm-n3", "minutes": 60}]}])
    events = run(PlanRequest(text="Bangalore, live music and a walk, ₹2000, 4 hours"), settings, world, fake)
    assert fake.planner_seen and fake.planner_seen[0].startswith("Context report")
    assert any(e.get("tool") == "checkCoverage" for e in events if e["type"] == "step")


# ---------- the writer never leaves a sentence cut off ----------

def test_unfinished_parts_go_back_to_the_planners_words():
    plan = Plan(summary="Planner summary.", tradeoffs=["Planner trade-off."], backup="Planner backup.")
    stream = writer_agent.TagStream()
    for _ in stream.feed("<summary>A calm day.</summary><tradeoffs>I chose quiet over"):
        pass
    out = writer_agent.finish(stream.parts, plan, stream.closed)
    assert out.summary == "A calm day." and out.tradeoffs == ["Planner trade-off."] and out.backup == "Planner backup."


def test_cut_off_writer_still_sends_a_clean_story(settings, world):
    fake = FakeLLM(parse={"energy": "low"},
                   replies=[{"stops": [{"id": "osm-n1", "minutes": 60, "why": "Green."},
                                       {"id": "osm-n3", "minutes": 60, "why": "Veg."}], "summary": "s"}],
                   writer="<summary>Half a sente")
    events = run(PlanRequest(text="Bangalore, tired, a walk and veg food, ₹2000, 4 hours"), settings, world, fake)
    stories = [e for e in events if e["type"] == "story"]
    assert stories and stories[-1]["summary"] == final_plan(events)["plan"]["summary"]


# ---------- one model per layer ----------

def test_each_layer_can_use_its_own_model(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "base")
    monkeypatch.setenv("PLANNER_LLM_MODEL", "big")
    monkeypatch.setenv("WRITER_LLM_MODEL", "")
    s = load_settings()
    assert s.layer_models == {"preferences": "base", "planner": "big", "writer": "base"}
    llm = LLMClient("https://llm.test/v1", "base", "k", models={"preferences": "small", "planner": "big"})
    assert llm.model_for("route") == "small" and llm.model_for("plan_2") == "big" and llm.model_for("write") == "base"


# ---------- event leads ----------

def test_listing_pages_are_not_stops():
    from app.tools.events import is_listing
    assert is_listing("Comedy Shows Live in Mumbai", "https://in.bookmyshow.com/explore/comedy-shows-mumbai")
    assert is_listing("Movie Tickets Online Booking", "https://in.bookmyshow.com/explore/movies-bengaluru")
    assert not is_listing("Zakir Khan live at NCPA", "https://in.bookmyshow.com/events/zakir-khan-live/ET00412345")


def test_stale_leads_are_dropped():
    from app.tools.events import is_stale
    sat = [date(2026, 12, 19)]
    assert is_stale("Dev Deepawali boat ride", "", sat)
    assert is_stale("Jazz night 2024", "", sat)
    assert is_stale("Open mic on 5 Dec https://x.test", "", sat)
    assert not is_stale("Open mic 19 Dec", "Shows every Saturday till Jan 30", sat)
    assert not is_stale("Christmas market", "", sat)
