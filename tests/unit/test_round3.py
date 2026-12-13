"""Round 3: opening hours, group size and when to leave."""

from app.contracts import Candidate, PlanRequest, Preferences
from app.tools import hours, planning
from app.tools.preferences import parse_people
from tests.unit.test_agent import final_plan, run

SAT = 5


def test_hours_parsing():
    spec = "Mo-Fr 09:00-18:00; Sa 10:00-14:00; Su off"
    assert hours.open_at(spec, SAT, 600, 800) is True
    assert hours.open_at(spec, SAT, 800, 900) is False          # runs past 14:00
    assert hours.open_at(spec, 6, 600, 700) is False            # Sunday off
    assert hours.open_at("Mo-Fr 09:00-18:00", SAT, 600, 700) is False  # days left out are closed
    assert hours.open_at("Fr-Sa 18:00-02:00", 6, 30, 90) is True       # Saturday night runs into Sunday
    assert hours.open_at("24/7", SAT, 0, 1439) is True
    assert hours.open_at("Mo-Su 10:00-22:00; PH off", SAT, 600, 700) is True
    assert hours.open_at("sunrise-sunset", SAT, 600, 700) is None      # not understood, so unknown
    assert hours.day_text("Sa 10:00-14:00,17:00-22:00", SAT) == "open 10:00-14:00, 17:00-22:00"
    assert hours.closes("10:00-22:00", SAT, 700) == "22:00" and hours.closes("24/7", SAT, 700) == ""


def place(cid, name, kind, cat, hours_spec="", cost=0, lat=12.97, lon=77.60):
    return Candidate(id=cid, name=name, kind=kind, category=cat, cost_pp=cost, duration_min=60, lat=lat, lon=lon,
                     hours=hours_spec)


def prefs(**kw):
    base = dict(city="Bangalore", budget=2000, currency="INR", hours=3, start_time="18:00", date="2026-12-19",
                interests=["books", "food"])
    return Preferences(**(base | kw))


def test_checker_and_rules_respect_closing_times():
    shop = place("a", "Day Books", "activity", "bookshop", "Mo-Su 10:00-18:00")
    late = place("b", "Night Books", "activity", "bookshop", "Mo-Su 10:00-23:00")
    cafe = place("c", "Late Cafe", "food", "cafe", "11:00-23:30", cost=300)
    p = prefs()
    plan = planning.schedule([(shop, 60, ""), (cafe, 60, "")], p, "Bangalore")
    assert "closed" in {i.code for i in planning.validate(plan, p, {c.id: c for c in (shop, cafe)}, {})}
    ruled = planning.rule_plan(p, [shop, late, cafe], {}, "Bangalore")
    assert "a" not in [s.candidate_id for s in ruled.stops]
    assert all(s.open_note.startswith("Open until") for s in ruled.stops)
    table = planning.candidate_table([shop, place("d", "Sunday Shop", "activity", "bookshop", "Su 10:00-18:00")], "INR", SAT)
    assert "open 10:00-18:00" in table and "closed that day" in table


def test_group_size_from_words():
    assert parse_people("plan for 4 of us") == 4
    assert parse_people("with 2 friends under 2000") == 3
    assert parse_people("family of three") == 3
    assert parse_people("date night in Bandra") == 2
    assert parse_people("for 4 hours in Pune") is None and parse_people("for 30 minutes") is None


def test_group_costs_count_people_and_shared_rides():
    a = place("a", "Gallery", "activity", "gallery", cost=200, lat=12.97, lon=77.60)
    b = place("b", "Cafe", "food", "cafe", cost=300, lat=13.03, lon=77.64)  # far enough to need a ride
    solo = planning.schedule([(a, 60, ""), (b, 60, "")], prefs(), "Bangalore")
    four = planning.schedule([(a, 60, ""), (b, 60, "")], prefs(people=4), "Bangalore")
    fare = solo.stops[1].travel_cost
    assert fare > 0 and four.stops[1].travel_cost == 2 * fare      # 4 people take 2 rides
    assert four.total_cost == 4 * 500 + 2 * fare and four.people == 4


def test_leave_by_needs_a_shared_location(settings, world):
    shared = final_plan(run(PlanRequest(text="Bangalore Saturday, 4 hours, ₹2000, books and food for 2 of us",
                                        lat=12.95, lon=77.58), settings, world))["plan"]
    assert shared["leave_by"] and shared["first_leg_min"] > 0 and shared["people"] == 2
    unshared = final_plan(run(PlanRequest(text="Bangalore Saturday, 4 hours, ₹2000, books and food"),
                              settings, world))["plan"]
    assert unshared["leave_by"] == "" and unshared["people"] == 1
