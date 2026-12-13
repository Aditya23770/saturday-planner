"""Multi-city trips keep one city a day, in order, and the money the days leave over gets concrete ideas."""
from app.agents.planner import budget_gap, route_day_problems
from app.contracts import Candidate, ComposeOut, Preferences
from app.orchestrator.agent import route_split, spend_ideas
from app.tools.explore import specials_excerpt, specials_query
from app.tools.planning import city_of


def _c(i, city="", cost=0, kind="activity"):
    return Candidate(id=i, name=i, kind=kind, category="museum", lat=1.0, lon=1.0, cost_pp=cost,
                     tags=[f"city:{city}"] if city else [])


def _data(*days):
    return {"options": [{"stops": [{"id": i, "minutes": 60} for i in d]} for d in days]}


PREFS = Preferences(city="Paris", route=["Amsterdam", "Prague"], days=3, budget=1000, people=1)
BY_ID = {c.id: c for c in [_c("p1"), _c("p2"), _c("a1", "Amsterdam"), _c("a2", "Amsterdam"),
                           _c("r1", "Prague"), _c("r2", "Prague")]}


def test_city_of_reads_the_tag():
    assert city_of(BY_ID["a1"], "Paris") == "Amsterdam"
    assert city_of(BY_ID["p1"], "Paris") == "Paris"


def test_route_in_order_passes():
    assert route_day_problems(_data(["p1", "p2"], ["a1", "a2"], ["r1", "r2"]), PREFS, BY_ID, "Paris", 3) == []


def test_mixed_day_out_of_order_and_missing_city_fail():
    codes = {i.code for i in route_day_problems(_data(["p1", "r1"], ["a1"], ["p2"]), PREFS, BY_ID, "Paris", 3)}
    assert "mixed_cities" in codes
    codes = {i.code for i in route_day_problems(_data(["a1"], ["p1"], ["p2"]), PREFS, BY_ID, "Paris", 3)}
    assert {"route_order", "missing_city"} <= codes


def test_route_split_is_fair():
    assert route_split(["Paris", "Amsterdam", "Prague"], 7) == [("Paris", 3), ("Amsterdam", 2), ("Prague", 2)]


def test_budget_gap_counts_people():
    prefs = PREFS.model_copy(update={"people": 2})
    by_id = {"x": _c("x", cost=100), "y": _c("y", cost=50)}
    assert budget_gap(_data(["x"], ["y"]), prefs, by_id, "Paris", 2) == (300, 2000)


def test_extras_parse_and_need_a_read_page():
    out = ComposeOut.model_validate({"options": [{"stops": [{"id": "p1", "minutes": 60}]}],
                                     "extras": [{"title": "Stroopwafel at Albert Cuyp", "kind": "Food",
                                                 "city": "Amsterdam", "url": "https://a.example/x"},
                                                {"bad": True}]})
    assert len(out.extras) == 1 and out.extras[0].kind == "food"
    ideas = spend_ideas([e.model_dump() for e in out.extras] + [{"title": "Made up", "url": "https://no.example"}],
                        {"https://a.example/x"})
    assert [i.title for i in ideas] == ["Stroopwafel at Albert Cuyp"]


def test_specials_search_follows_interests_and_keeps_priced_lines():
    q = specials_query("Prague", ["books", "history"])
    assert "Prague" in q and "bookshops" in q and "antiques" in q
    md = "Intro text here\n- Try trdelník at Old Town stalls for 120 CZK\n- Antique shops on Mikulandská street are famous"
    got = specials_excerpt(md)
    assert got.startswith("Try trdelník") and "Antique" in got
