"""Round 4: days out with children and step-free access."""

from app.contracts import Candidate, PlanRequest, Preferences
from app.tools import planning
from app.tools.places import _to_candidate
from tests.unit.test_agent import final_plan, run


def place(cid, name, kind, cat, step_free=None, cost=100):
    return Candidate(id=cid, name=name, kind=kind, category=cat, cost_pp=cost, duration_min=60, lat=12.97, lon=77.60,
                     step_free=step_free)


def prefs(**kw):
    return Preferences(**({"city": "Bangalore", "budget": 2000, "currency": "INR", "hours": 3, "start_time": "11:00",
                          "date": "2026-12-19", "interests": ["food"]} | kw))


def test_map_tags_become_step_free_and_kid_places():
    ramp = _to_candidate({"type": "node", "id": 1, "lat": 1, "lon": 1,
                          "tags": {"name": "Play Park", "leisure": "playground", "wheelchair": "limited"}}, "INR")
    steps = _to_candidate({"type": "node", "id": 2, "lat": 1, "lon": 1,
                           "tags": {"name": "Old Fort", "tourism": "zoo", "wheelchair": "no"}}, "INR")
    assert (ramp.category, ramp.step_free, ramp.indoor, ramp.cost_pp) == ("playground", True, False, 0)
    assert (steps.category, steps.step_free) == ("zoo", False)


def test_children_rule_out_bars():
    pub, play, cafe = place("p", "Tap Room", "activity", "pub"), place("k", "Play Park", "activity", "playground"), \
        place("c", "Cafe", "food", "cafe")
    p = prefs(kids=True, interests=["food", "kids"])
    bad = planning.schedule([(pub, 60, ""), (cafe, 60, "")], p, "Bangalore")
    assert "adults_only" in {i.code for i in planning.validate(bad, p, {x.id: x for x in (pub, cafe)}, {})}
    ruled = planning.rule_plan(p, [pub, play, cafe], {}, "Bangalore")
    assert "p" not in [s.candidate_id for s in ruled.stops]


def test_step_free_needs():
    stairs, ramp, unknown = (place("s", "Hill Temple", "activity", "heritage", False),
                             place("r", "City Museum", "activity", "museum", True),
                             place("u", "Corner Cafe", "food", "cafe", None))
    p = prefs(step_free=True)
    issues = planning.validate(planning.schedule([(stairs, 60, ""), (unknown, 60, "")], p, "Bangalore"), p,
                               {x.id: x for x in (stairs, unknown)}, {})
    codes = {i.code for i in issues}
    assert "not_step_free" in codes and "step_free_unknown" in codes
    ruled = planning.rule_plan(p, [stairs, ramp, unknown], {}, "Bangalore")
    assert "s" not in [s.candidate_id for s in ruled.stops]
    assert "step-free" in planning.candidate_table([ramp], "INR")


def test_children_words_reach_the_plan(settings, world):
    e = final_plan(run(PlanRequest(text="Bangalore Saturday, 4 hours, ₹3000, with my 6 year old and wife"),
                       settings, world))
    assert e["prefs"]["kids"] is True and "kids" in e["prefs"]["interests"]


def test_tight_budget_keeps_the_movie_and_two_stops():
    cinema = place("m", "PVR Forum", "activity", "cinema", cost=350)
    cinema.duration_min = 150
    food, cafe, park = (place("f", "Grill House", "food", "restaurant", cost=450),
                        place("c", "Chai Point", "food", "cafe", cost=60), place("k", "Cubbon Park", "activity", "park", cost=0))
    p = prefs(budget=1500, people=3, hours=4, start_time="17:00", interests=["movies"], must_include=["a movie"])
    ruled = planning.rule_plan(p, [cinema, food, cafe, park], {}, "Bangalore")
    ids = [s.candidate_id for s in ruled.stops]
    assert "m" in ids and len(ids) >= 2
    assert ruled.total_cost <= 1500


def test_an_extra_interest_the_budget_cannot_cover_is_only_a_warning():
    cinema = place("m", "PVR Forum", "activity", "cinema", cost=350)
    cinema.duration_min = 150
    park, pub = place("k", "Cubbon Park", "activity", "park", cost=0), place("p", "Toit", "activity", "pub", cost=200)
    p = prefs(budget=1500, people=3, hours=4, start_time="17:00", interests=["movies", "nightlife"],
              must_include=["a movie"])
    plan = planning.schedule([(cinema, 150, ""), (park, 60, "")], p, "Bangalore")
    issues = planning.validate(plan, p, {x.id: x for x in (cinema, park, pub)}, {})
    missing = [i for i in issues if i.code == "missing_interest"]
    assert missing and missing[0].severity == "warning"


def test_an_interest_only_the_model_read_in_never_blocks_a_plan():
    cinema, park = place("m", "PVR Forum", "activity", "cinema", cost=200), place("k", "Ripon Park", "activity", "park")
    p = prefs(hours=4, interests=["kids", "movies"], inferred=["movies"])
    plan = planning.schedule([(park, 60, ""), (place("c", "Cafe", "food", "cafe"), 60, "")], p, "Chennai")
    issues = planning.validate(plan, p, {x.id: x for x in (cinema, park)}, {})
    assert all(i.severity != "error" for i in issues if i.code == "missing_interest")


def test_model_only_interests_are_marked_inferred():
    from datetime import date
    from app.contracts import PlanRequest
    from app.tools import preferences as pref_tool
    req = PlanRequest(text="A movie with friends in Bangalore on Saturday evening, ₹1500 for 3 of us, 4 hours")
    got, _ = pref_tool.merge(req, pref_tool.rule_preferences(req), {"city": "Bangalore", "interests": ["movies", "music"]},
                             date(2026, 12, 13))
    assert "movies" in got.interests and got.inferred == ["music"]
