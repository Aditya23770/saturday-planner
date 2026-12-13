"""Where your money goes: categories come from the plan itself, and what's left of the budget shows last."""

from app.contracts.models import JourneyInfo, Plan, StayInfo, Stop
from app.tools import breakdown


def _stop(cid, title, kind, cat, cost, ride=0):
    return Stop(candidate_id=cid, start="10:00", end="11:00", title=title, kind=kind, category=cat, cost=cost,
                travel_cost=ride)


def test_categories_follow_the_trip_and_leftover_closes_the_list():
    day1 = Plan(stops=[_stop("a", "Hampta Pass trek", "activity", "adventure", 2000),
                       _stop("b", "Cafe 1947", "food", "cafe", 500, ride=200)])
    day2 = Plan(stops=[_stop("c", "Hadimba Temple", "activity", "worship", 0),
                       _stop("d", "Old Manali market", "activity", "market", 300)])
    plan = Plan(stops=day1.stops, extra_days=[day2], essentials=3000,
                journey=JourneyInfo(mode="bus", round_trip_total=6000),
                stay=StayInfo(name="Pine Stay", nights=3, per_night=2000, total=6000))
    rows = breakdown.build(plan, 50000, people=2)
    by = {r.label: r for r in rows}
    assert by["Getting there"].amount == 6000 and "bus" in by["Getting there"].note
    assert by["Adventure"].amount == 4000 and "Hampta" in by["Adventure"].note
    assert by["Food and drinks"].amount == 1000 and by["Markets and shopping"].amount == 600
    assert "Sights and tickets" not in by             # a free temple costs nothing, so no row
    assert by["Rides between stops"].amount == 200
    assert rows[-1].kind == "left" and rows[-1].amount == 50000 - sum(r.amount for r in rows[:-1])
    assert [r.amount for r in rows[:-1]] == sorted((r.amount for r in rows[:-1]), reverse=True)


def test_a_plan_over_budget_says_so():
    plan = Plan(stops=[_stop("a", "Dinner", "food", "restaurant", 3000)])
    rows = breakdown.build(plan, 2000)
    assert rows[-1].kind == "over" and rows[-1].amount == 1000


def test_left_over_money_comes_with_ideas():
    plan = Plan(stops=[_stop("a", "Lunch", "food", "restaurant", 500)], essentials=2000,
                stay=StayInfo(name="A hotel near your stops", nights=3, per_night=3600, total=10800, source="estimate"))
    rows = breakdown.build(plan, 50000, ideas=["Paragliding at Solang"], days=4)
    assert rows[-1].label == "Free to explore and shop" and "Paragliding at Solang" in rows[-1].note
    assert "a day" in rows[-1].note
